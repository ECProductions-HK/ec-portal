from __future__ import annotations
import os
from pathlib import Path
from typing import Any
from datetime import datetime, timedelta
from fastapi import FastAPI, HTTPException, Request, Response, Form, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from supabase import create_client, Client
import uuid

BASE_DIR = Path(__file__).resolve().parent

def _require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(
            f"Missing required environment variable: {name}. "
            f"See parent_portal/.env.example"
        )
    return val

SUPABASE_URL = _require_env("SUPABASE_URL")
# Prefer SUPABASE_SERVICE_ROLE_KEY; accept legacy Render name SUPABASE_KEY
SUPABASE_SERVICE_ROLE_KEY = (
    os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    or os.environ.get("SUPABASE_KEY", "").strip()
)
if not SUPABASE_SERVICE_ROLE_KEY:
    raise RuntimeError(
        "Missing required environment variable: SUPABASE_SERVICE_ROLE_KEY "
        "(or legacy SUPABASE_KEY). See parent_portal/.env.example"
    )
SECRET_KEY = _require_env("SECRET_KEY")
ADMIN_PASSWORD = _require_env("ADMIN_PASSWORD")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)

DEBUG = os.environ.get("DEBUG", "").strip().lower() in {"1", "true", "yes"}
COOKIE_SECURE = not DEBUG

SESSION_DAYS = 7
ADMIN_SESSION_DAYS = 7
COOKIE_NAME = "ec_session"
ADMIN_COOKIE_NAME = "ec_admin_session"
OPS_WHATSAPP = os.environ.get("OPS_WHATSAPP", "85292653339").strip() or "85292653339"

# Payment instruction placeholders (founder fills via env on Render)
PAYME_LINK = os.environ.get("PAYME_LINK", "").strip()
PAYME_NOTE = os.environ.get("PAYME_NOTE", "").strip()
FPS_ACCOUNT_ID = os.environ.get("FPS_ACCOUNT_ID", "").strip()
FPS_ACCOUNT_NAME = os.environ.get("FPS_ACCOUNT_NAME", "").strip()

app = FastAPI(
    title="EC Productions Parent Portal",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.middleware("http")
async def add_noindex_header(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.cache = None

static_dir = BASE_DIR / "static"
if not static_dir.is_dir() and (BASE_DIR.parent / "static").is_dir():
    static_dir = BASE_DIR.parent / "static"

if static_dir.is_dir():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

def parent_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(SECRET_KEY, salt="ec-parent-session-v1")

def admin_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(SECRET_KEY, salt="ec-admin-session-v1")

def _cookie_kwargs(max_age: int) -> dict[str, Any]:
    return {
        "max_age": max_age,
        "httponly": True,
        "samesite": "lax",
        "secure": COOKIE_SECURE,
        "path": "/",
    }

def load_parent_session(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        return parent_serializer().loads(raw, max_age=SESSION_DAYS * 24 * 3600)
    except (BadSignature, SignatureExpired, Exception):
        return None

def is_admin_authenticated(request: Request) -> bool:
    raw = request.cookies.get(ADMIN_COOKIE_NAME)
    if not raw:
        return False
    try:
        data = admin_serializer().loads(raw, max_age=ADMIN_SESSION_DAYS * 24 * 3600)
        return data.get("admin") is True
    except (BadSignature, SignatureExpired, Exception):
        return False

def get_album_by_token(token: str) -> dict[str, Any] | None:
    res = supabase.table("albums").select("*").eq("token", token).execute()
    return res.data[0] if res.data else None

def get_photos_for_album(album_id: str) -> list[dict[str, str]]:
    res = supabase.table("photos").select("filename, watermarked_url").eq("album_id", album_id).execute()
    return res.data

def payment_context() -> dict[str, str]:
    return {
        "ops_whatsapp": OPS_WHATSAPP,
        "payme_link": PAYME_LINK,
        "payme_note": PAYME_NOTE,
        "fps_account_id": FPS_ACCOUNT_ID,
        "fps_account_name": FPS_ACCOUNT_NAME,
    }

# ==========================================
# Health
# ==========================================

@app.get("/health")
def health():
    return JSONResponse({"ok": True})

# ==========================================
# 面向家長：前端相簿與下單路由
# ==========================================

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse(request, "invalid.html", {
        "title": "請掃學生卡上的 QR Code", 
        "detail": "此網站不提供公開目錄。請使用派發的實體卡進入。"
    })

@app.get("/g/s/{token}")
@app.get("/g/c/{token}")
def qr_login(token: str, request: Request):
    album = get_album_by_token(token)
    if not album:
        return templates.TemplateResponse(request, "invalid.html", {
            "title": "無效或未啟用的 QR Code", 
            "detail": "請確認卡片是否正確，或聯絡 EC Productions。"
        }, status_code=404)
    
    resp = RedirectResponse(f"/gallery/{album['id']}", status_code=302)
    session_data = {
        "album_id": album["id"], 
        "title": album["title"], 
        "kind": album["kind"],
        "student_id": album.get("student_id", "")
    }
    token_str = parent_serializer().dumps(session_data)
    resp.set_cookie(COOKIE_NAME, token_str, **_cookie_kwargs(SESSION_DAYS * 24 * 3600))
    return resp

@app.get("/gallery", response_class=HTMLResponse)
def gallery_redirect(request: Request):
    session_data = load_parent_session(request.cookies.get(COOKIE_NAME))
    if not session_data:
        return RedirectResponse("/", status_code=302)
    return RedirectResponse(f"/gallery/{session_data['album_id']}", status_code=302)

@app.get("/gallery/{album_id}", response_class=HTMLResponse)
def album_page(album_id: str, request: Request):
    session_data = load_parent_session(request.cookies.get(COOKIE_NAME))
    if not session_data:
        return RedirectResponse("/", status_code=302)
        
    if session_data["album_id"] != album_id:
        raise HTTPException(status_code=403, detail="Forbidden")
        
    photos = get_photos_for_album(album_id)
    is_group = session_data["kind"] == "group"
    
    return templates.TemplateResponse(request, "album.html", {
        "album_id": album_id,
        "title": session_data["title"],
        "photos": photos,
        "is_group": is_group
    })

@app.post("/cart/checkout", response_class=HTMLResponse)
def checkout_page(request: Request, selected_photos: list[str] = Form(...), album_id: str = Form(...)):
    session_data = load_parent_session(request.cookies.get(COOKIE_NAME))
    if not session_data:
        return RedirectResponse("/", status_code=302)

    if not selected_photos:
        return RedirectResponse(f"/gallery/{album_id}", status_code=302)

    is_group = session_data["kind"] == "group"
    
    return templates.TemplateResponse(request, "checkout.html", {
        "album_id": album_id,
        "selected_photos": selected_photos,
        "student_title": session_data["title"],
        "is_group": is_group,
        **payment_context(),
    })

@app.post("/order/submit", response_class=HTMLResponse)
async def order_submit(
    request: Request,
    album_id: str = Form(...),
    contact_phone: str = Form(...),
    student_name: str = Form(""),
    receipt: UploadFile = File(...),
    item_data: list[str] = Form(...)
):
    session_data = load_parent_session(request.cookies.get(COOKIE_NAME))
    if not session_data:
        return RedirectResponse("/", status_code=302)

    is_group = session_data["kind"] == "group"
    final_student_title = session_data["title"]
    if is_group and student_name.strip():
        final_student_title = f"{session_data['title']} (學生: {student_name.strip()})"

    total_amount = 0
    parsed_items = []

    for entry in item_data:
        parts = entry.split("|")
        if len(parts) == 3:
            filename, opt, qty_str = parts
            try:
                qty = int(qty_str)
            except ValueError:
                qty = 1
        elif len(parts) == 2:
            filename, opt = parts
            qty = 1
        else:
            continue
            
        if qty <= 0:
            continue
        
        if opt == "5r_lam":
            price = 7
            opt_name = "5R過膠"
        elif opt == "5r_frame":
            price = 10
            opt_name = "5R過膠連框裱"
        elif opt == "8r_lam":
            price = 13
            opt_name = "8R過膠"
        elif opt == "8r_frame":
            price = 15
            opt_name = "8R過膠連框裱"
        else:
            price = 7
            opt_name = "5R過膠"
            
        total_amount += price * qty
        parsed_items.append({
            "filename": filename,
            "option_name": opt_name,
            "qty": qty,
            "price": price * qty
        })

    receipt_filename = f"receipts/{uuid.uuid4()}_{receipt.filename}"
    receipt_bytes = await receipt.read()
    
    try:
        supabase.storage.from_("receipts").upload(receipt_filename, receipt_bytes, file_options={"content-type": receipt.content_type})
        receipt_url = supabase.storage.from_("receipts").get_public_url(receipt_filename)
    except Exception as e:
        receipt_url = "upload_failed_or_pending"

    items_text_list = "\n".join([f"- {item['filename']} ({item['option_name']} x {item['qty']}) - ${item['price']} HKD" for item in parsed_items])

    try:
        supabase.table("orders").insert({
            "album_id": album_id,
            "student_title": final_student_title,
            "total_amount": total_amount,
            "contact_phone": contact_phone,
            "receipt_url": receipt_url,
            "payment_status": "pending_verification",
            "items": parsed_items
        }).execute()
    except Exception as e:
        print("DB order insert error:", e)
        return templates.TemplateResponse(request, "invalid.html", {
            "title": "訂單未能儲存",
            "detail": "系統暫時無法寫入訂單，請稍後再試，或 WhatsApp 聯絡我們：" + OPS_WHATSAPP,
        }, status_code=500)

    whatsapp_message = (
        f"【新選相訂單通知】\n"
        f"對象: {final_student_title}\n"
        f"聯絡電話: {contact_phone}\n"
        f"總金額: ${total_amount} HKD\n\n"
        f"選購明細:\n{items_text_list}\n\n"
        f"轉帳收據截圖: {receipt_url}"
    )

    return templates.TemplateResponse(request, "success.html", {
        "student_title": final_student_title,
        "total_amount": total_amount,
        "whatsapp_message": whatsapp_message,
        "ops_whatsapp": OPS_WHATSAPP,
        "album_id": album_id
    })

@app.post("/logout")
def logout():
    resp = RedirectResponse("/", status_code=302)
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp

# ==========================================
# 🌟 面向後勤：CMS 圖形化後台管理系統路由
# ==========================================

@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(request: Request):
    if not is_admin_authenticated(request):
        return templates.TemplateResponse(request, "admin_login.html", {})
    
    try:
        res = supabase.table("orders").select("*").order("created_at", desc=True).execute()
        orders_data = res.data
        
        for order in orders_data:
            if order.get("created_at"):
                try:
                    clean_time = order["created_at"].split("+")[0].split("Z")[0]
                    utc_dt = datetime.fromisoformat(clean_time)
                    hkt_dt = utc_dt + timedelta(hours=8)
                    order["created_at"] = hkt_dt.strftime("%Y-%m-%d %H:%M")
                except Exception:
                    pass
                    
    except Exception as e:
        orders_data = []
        print("Fetch orders error:", e)

    return templates.TemplateResponse(request, "admin.html", {"orders": orders_data})

@app.post("/admin/login", response_class=HTMLResponse)
def admin_login(request: Request, password: str = Form(...)):
    if password == ADMIN_PASSWORD:
        resp = RedirectResponse("/admin", status_code=302)
        token_str = admin_serializer().dumps({"admin": True})
        resp.set_cookie(
            ADMIN_COOKIE_NAME,
            token_str,
            **_cookie_kwargs(ADMIN_SESSION_DAYS * 24 * 3600),
        )
        return resp
    
    return templates.TemplateResponse(request, "admin_login.html", {"error": "密碼錯誤，請重新輸入。"})

@app.post("/admin/update_status")
def admin_update_status(request: Request, order_id: int = Form(...), new_status: str = Form(...)):
    if not is_admin_authenticated(request):
        return RedirectResponse("/admin", status_code=302)
    
    try:
        supabase.table("orders").update({"payment_status": new_status}).eq("id", order_id).execute()
    except Exception as e:
        print("Update status error:", e)
        
    return RedirectResponse("/admin", status_code=302)

@app.get("/admin/logout")
def admin_logout():
    resp = RedirectResponse("/admin", status_code=302)
    resp.delete_cookie(ADMIN_COOKIE_NAME, path="/")
    return resp
