"""FastAPI server: API cho giao diện quản lý + WebSocket cho dashboard và cho Raspberry Pi."""
import asyncio
import csv
import io
import ipaddress
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import cv2
from fastapi import (Body, Depends, FastAPI, HTTPException, Query, Request, WebSocket,
                     WebSocketDisconnect)
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import auth, config, db, payments, stats
from . import secure_channel as sc
from .detector import (KINDS, DetectionEngine, FrameSource, list_models, load_selection,
                       make_detector, render_frame, save_selection)
from . import layout as layout_mod
from .layout import Layout
from . import plates as plate_mod
from .plates import PlateReader, clean, is_valid, pretty, save_cam
from .state import LotState, calc_fee


class PiConn:
    """Một kết nối Pi ĐÃ XÁC THỰC: mọi tin gửi đi đều được ký bằng khóa phiên."""

    def __init__(self, ws, sess, ip, device, tls):
        self.ws, self.sess, self.ip, self.device, self.tls = ws, sess, ip, device, tls
        self.lock = asyncio.Lock()  # ký + gửi tuần tự để seq đến Pi đúng thứ tự

    async def send(self, body):
        async with self.lock:
            await self.ws.send_json(self.sess.seal(body))

    async def close(self, code=1000):
        try:
            await self.ws.close(code=code)
        except Exception:
            pass


class AuthGuard:
    """Chống dò khóa: một IP sai MAX_FAILS lần trong WINDOW giây thì bị chặn BLOCK giây."""
    MAX_FAILS, WINDOW, BLOCK = 5, 300, 300

    def __init__(self):
        self.fails, self.blocked = {}, {}

    def is_blocked(self, ip):
        if self.blocked.get(ip, 0) > time.time():
            return True
        self.blocked.pop(ip, None)
        return False

    def fail(self, ip):
        """Ghi một lần sai; trả về True nếu IP vừa bị chặn."""
        now = time.time()
        recent = [t for t in self.fails.get(ip, []) if now - t < self.WINDOW] + [now]
        if len(recent) >= self.MAX_FAILS:
            self.fails.pop(ip, None)
            self.blocked[ip] = now + self.BLOCK
            return True
        self.fails[ip] = recent
        return False

    def ok(self, ip):
        self.fails.pop(ip, None)


def _is_loopback(ip):
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


class Hub:
    """Quản lý kết nối WebSocket: dashboard (nhiều) và Pi (một)."""

    def __init__(self):
        self.dash = set()
        self.pi = None
        self.pi_info = {}
        self.pi_telemetry = {}
        self.pi_seen = 0.0
        self.loop = None

    def threadsafe(self, coro_fn, *args):
        if self.loop and self.loop.is_running():
            asyncio.run_coroutine_threadsafe(coro_fn(*args), self.loop)

    async def to_dash(self, msg):
        for ws in list(self.dash):
            try:
                await ws.send_json(msg)
            except Exception:
                self.dash.discard(ws)

    async def to_pi(self, msg):
        conn = self.pi
        if conn:
            try:
                await conn.send(msg)
                return True
            except Exception:
                if self.pi is conn:
                    self.pi = None
        return False


hub = Hub()
pi_guard = AuthGuard()
login_guard = AuthGuard()  # đăng nhập web
pi_pending = 0  # số kết nối Pi đang bắt tay
layout = state = source = engine = None
plates = PlateReader()  # camera biển số ESP32-CAM + mô hình ALPR
plates.on_change = lambda: hub.threadsafe(push_state)   # có xe đang chờ ở cổng / quét xong -> báo dashboard
detector_sel = None  # {"kind", "model", "threshold"} đang dùng


def device_info():
    pi_online = hub.pi is not None
    det = engine.detector
    return {
        "plate": plates.status(),
        "pi": {"online": pi_online, "ip": hub.pi_info.get("ip"), "last_seen": hub.pi_seen,
               "telemetry": hub.pi_telemetry if pi_online else {}, "info": hub.pi_info},
        "camera": {"online": source.online(), "fps": round(source.fps, 1), "source": source.source,
                   "error": source.error},
        "detector": {"name": engine.name, "fps": round(engine.fps, 1), "error": engine.error,
                     "has_reference": config.REFERENCE_PATH.exists(), "boxes": len(engine.boxes),
                     "model": detector_sel.get("model"),
                     "threshold": getattr(det, "threshold", None),
                     "default_threshold": getattr(det, "default_threshold", None),
                     # xác suất có xe từng ô (chỉ mô hình phân loại) — để chỉnh ngưỡng trên trang Thiết bị
                     "probs": {layout.label(s): round(p, 3) for s, p in getattr(det, "probs", {}).items()
                               if s in layout.slots}},
    }


def full_state():
    snap = state.snapshot()
    snap["devices"] = device_info()
    snap["now"] = time.time()
    return snap


def pi_layout_msg():
    return {"type": "layout", "lot": layout.screen()}


def pi_state_msg():
    return {"type": "state", "slots": state.pi_slots(), "free": state.free_count(),
            "total": len(layout.slot_ids)}


async def push_state():
    await hub.to_dash({"type": "state", "data": full_state()})
    await hub.to_pi(pi_state_msg())


def on_state_event(kind, payload):
    if kind == "state":
        hub.threadsafe(push_state)
    elif kind == "event":
        hub.threadsafe(hub.to_dash, {"type": "event", "data": payload})
    elif kind == "plate":
        hub.threadsafe(hub.to_dash, {"type": "plate", "data": payload})
    elif kind == "payment":   # có xe chờ thanh toán / vừa thanh toán -> trang Thu phí tải lại
        hub.threadsafe(hub.to_dash, {"type": "payment", "data": payload})


async def ticker():
    while True:
        await asyncio.sleep(2)
        state.sweep_reservations()
        await hub.to_dash({"type": "state", "data": full_state()})


@asynccontextmanager
async def lifespan(app):
    global layout, state, source, engine, detector_sel
    db.init()
    auth.ensure_admin()
    layout = Layout()
    state = LotState(layout)
    source = FrameSource()
    source.start()
    if config.VIDEO_SOURCE != "auto":
        source.set_source(config.VIDEO_SOURCE)
    detector_sel = load_selection()
    engine = DetectionEngine(layout, state, source, make_detector(layout, detector_sel))
    engine.start()
    hub.loop = asyncio.get_running_loop()
    state.listeners.append(on_state_event)
    task = asyncio.create_task(ticker())
    threading.Thread(target=plates.ensure_model, daemon=True).start()
    print(f"[server] detector={engine.name} model={detector_sel.get('model')} source={config.VIDEO_SOURCE} "
          f"{'| ' + engine.error if engine.error else ''}")
    yield
    task.cancel()
    engine.stop()
    source.stop()


# tài liệu API tự sinh (/docs) lộ toàn bộ danh sách API -> chỉ bật khi đặt API_DOCS=1 (lúc phát triển)
_docs = config.API_DOCS
app = FastAPI(title="Smart Parking", lifespan=lifespan, docs_url="/docs" if _docs else None,
              redoc_url=None, openapi_url="/openapi.json" if _docs else None)

# Header bảo mật cho mọi trang/API: chặn nhúng trang vào iframe (clickjacking), chặn đoán kiểu file, không gửi URL
# (có token ảnh/stream) sang trang khác qua Referer, chỉ cho chạy script của chính server (CSP), API không lưu cache.
SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
    (b"content-security-policy",
     b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
     b"font-src 'self' https://fonts.gstatic.com data:; img-src 'self' data: blob:; connect-src 'self' ws: wss:; "
     b"frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'"),
]


class SecurityMiddleware:
    """ASGI thuần (không đệm nội dung -> luồng MJPEG vẫn chạy):
    - máy KHÁC truy cập bằng http:// (khi HTTP_HOST mở ra mạng) -> chuyển hẳn sang https://<host>:TLS_PORT
      (mật khẩu, token không đi dạng chữ rõ trong LAN). Máy này (localhost) vẫn dùng http được.
    - gắn SECURITY_HEADERS vào mọi câu trả lời."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        client = (scope.get("client") or ("", 0))[0]
        if config.WEB_FORCE_HTTPS and scope.get("scheme") == "http" and not _is_loopback(client):
            host = dict(scope.get("headers") or []).get(b"host", b"").decode().rsplit(":", 1)[0] or "localhost"
            qs = scope.get("query_string", b"").decode()
            loc = f"https://{host}:{config.TLS_PORT}{scope.get('path', '/')}{'?' + qs if qs else ''}"
            await send({"type": "http.response.start", "status": 308,
                        "headers": [(b"location", loc.encode()), (b"content-length", b"0"), *SECURITY_HEADERS]})
            return await send({"type": "http.response.body", "body": b""})
        is_api = scope.get("path", "").startswith("/api/")

        async def send_wrapped(msg):
            if msg["type"] == "http.response.start":
                headers = list(msg.get("headers") or [])
                have = {k.lower() for k, _ in headers}
                headers += [h for h in SECURITY_HEADERS if h[0] not in have]
                if is_api and b"cache-control" not in have:
                    headers.append((b"cache-control", b"no-store"))
                msg = {**msg, "headers": headers}
            await send(msg)

        await self.app(scope, receive, send_wrapped)


app.add_middleware(SecurityMiddleware)


# ----------------------------------------------------------------- auth
class LoginBody(BaseModel):
    username: str
    password: str


def _ip(request: Request):
    return request.client.host if request.client else "?"


@app.post("/api/auth/login")
def login(body: LoginBody, request: Request):
    ip = _ip(request)
    if login_guard.is_blocked(ip):
        raise HTTPException(429, f"Đăng nhập sai quá nhiều lần, thử lại sau {AuthGuard.BLOCK // 60} phút")
    u = db.one("SELECT * FROM users WHERE username=?", (body.username.strip(),))
    if not u or not auth.verify_password(body.password, u["password_hash"]):
        if login_guard.fail(ip):
            state.log("warning", "security", f"Đăng nhập web sai {AuthGuard.MAX_FAILS} lần từ {ip} — chặn "
                                             f"{AuthGuard.BLOCK // 60} phút")
        raise HTTPException(401, "Sai tên đăng nhập hoặc mật khẩu")
    if not u["active"]:
        raise HTTPException(403, "Tài khoản đã bị khóa, liên hệ quản lý")
    login_guard.ok(ip)
    return {"token": auth.make_token(u), "user": auth.public_user(u)}


@app.get("/api/auth/me")
def me(user=Depends(auth.current_user)):
    return auth.public_user(db.one("SELECT * FROM users WHERE id=?", (user["uid"],)))


class ChangePasswordBody(BaseModel):
    old_password: str
    new_password: str


@app.post("/api/auth/change-password")
def change_password(body: ChangePasswordBody, request: Request, user=Depends(auth.current_user)):
    ip = _ip(request)
    if login_guard.is_blocked(ip):
        raise HTTPException(429, f"Nhập sai quá nhiều lần, thử lại sau {AuthGuard.BLOCK // 60} phút")
    u = db.one("SELECT * FROM users WHERE id=?", (user["uid"],))
    if not auth.verify_password(body.old_password, u["password_hash"]):
        login_guard.fail(ip)
        raise HTTPException(400, "Mật khẩu hiện tại không đúng")
    auth.check_password(body.new_password, u["username"])
    if body.new_password == body.old_password:
        raise HTTPException(400, "Mật khẩu mới phải khác mật khẩu hiện tại")
    db.execute("UPDATE users SET password_hash=?, must_change=0, token_ver=token_ver+1 WHERE id=?",
               (auth.hash_password(body.new_password), u["id"]))
    state.log("info", "account", f"Tài khoản {u['username']} đổi mật khẩu (các phiên đăng nhập khác bị đăng xuất)")
    u = db.one("SELECT * FROM users WHERE id=?", (u["id"],))
    return {"token": auth.make_token(u), "user": auth.public_user(u)}


# ----------------------------------------------------------------- quản lý tài khoản (chỉ quản lý)
ROLE_TEXT = {"admin": "quản lý", "viewer": "nhân viên"}


def _get_user(uid: int):
    u = db.one("SELECT * FROM users WHERE id=?", (uid,))
    if not u:
        raise HTTPException(404, "Không tìm thấy tài khoản")
    return u


def _keep_one_admin(u: dict):
    """Không cho khóa / hạ quyền / xóa quản lý cuối cùng đang hoạt động."""
    if u["role"] == "admin" and u["active"] and auth.active_admins() <= 1:
        raise HTTPException(400, "Phải còn ít nhất một tài khoản quản lý đang hoạt động")


@app.get("/api/users")
def list_users(user=Depends(auth.require_admin)):
    rows = db.query("SELECT id, username, role, active, must_change, created_at FROM users ORDER BY id")
    for r in rows:
        r["active"], r["must_change"] = bool(r["active"]), bool(r["must_change"])
    return rows


class NewUserBody(BaseModel):
    username: str
    password: str
    role: str = "viewer"


@app.post("/api/users")
def create_user(body: NewUserBody, user=Depends(auth.require_admin)):
    name = auth.check_username(body.username)
    if body.role not in auth.ROLES:
        raise HTTPException(400, "Vai trò không hợp lệ")
    auth.check_password(body.password, name)
    if db.one("SELECT id FROM users WHERE username=? COLLATE NOCASE", (name,)):
        raise HTTPException(400, f"Tên đăng nhập '{name}' đã tồn tại")
    # mật khẩu do quản lý đặt -> người dùng phải đổi sau lần đăng nhập đầu
    db.execute("INSERT INTO users(username,password_hash,role,created_at,must_change) VALUES(?,?,?,?,1)",
               (name, auth.hash_password(body.password), body.role, db.now_iso()))
    state.log("info", "account", f"Quản lý {user['sub']} tạo tài khoản {ROLE_TEXT[body.role]} '{name}'")
    return {"ok": True}


class UpdateUserBody(BaseModel):
    role: str | None = None
    active: bool | None = None


@app.patch("/api/users/{uid}")
def update_user(uid: int, body: UpdateUserBody, user=Depends(auth.require_admin)):
    u = _get_user(uid)
    if uid == user["uid"]:
        raise HTTPException(400, "Không thể tự đổi quyền hoặc tự khóa tài khoản của mình")
    changes = []
    if body.role is not None and body.role != u["role"]:
        if body.role not in auth.ROLES:
            raise HTTPException(400, "Vai trò không hợp lệ")
        _keep_one_admin(u)
        db.execute("UPDATE users SET role=? WHERE id=?", (body.role, uid))
        u["role"] = body.role
        changes.append(f"đổi quyền thành {ROLE_TEXT[body.role]}")
    if body.active is not None and body.active != bool(u["active"]):
        if not body.active:
            _keep_one_admin(u)
        db.execute("UPDATE users SET active=? WHERE id=?", (int(body.active), uid))
        changes.append("mở khóa" if body.active else "khóa")
    if changes:
        state.log("info", "account", f"Quản lý {user['sub']} {', '.join(changes)} tài khoản '{u['username']}'")
    return {"ok": True}


class ResetPasswordBody(BaseModel):
    password: str


@app.post("/api/users/{uid}/reset-password")
def reset_password(uid: int, body: ResetPasswordBody, user=Depends(auth.require_admin)):
    u = _get_user(uid)
    if uid == user["uid"]:
        raise HTTPException(400, "Đổi mật khẩu của chính mình ở mục Đổi mật khẩu")
    auth.check_password(body.password, u["username"])
    db.execute("UPDATE users SET password_hash=?, must_change=1, token_ver=token_ver+1 WHERE id=?",
               (auth.hash_password(body.password), uid))
    state.log("info", "account", f"Quản lý {user['sub']} đặt lại mật khẩu tài khoản '{u['username']}'")
    return {"ok": True}


@app.delete("/api/users/{uid}")
def delete_user(uid: int, user=Depends(auth.require_admin)):
    u = _get_user(uid)
    if uid == user["uid"]:
        raise HTTPException(400, "Không thể tự xóa tài khoản của mình")
    _keep_one_admin(u)
    db.execute("DELETE FROM users WHERE id=?", (uid,))
    state.log("info", "account", f"Quản lý {user['sub']} xóa tài khoản '{u['username']}'")
    return {"ok": True}


# ----------------------------------------------------------------- dữ liệu
@app.get("/api/layout")
def get_layout(user=Depends(auth.current_user)):
    return layout.public()


@app.post("/api/layout/validate")
def validate_layout(data: dict = Body(...), user=Depends(auth.require_admin)):
    errors, warnings = layout_mod.validate(data)
    return {"errors": errors, "warnings": warnings}


_reload_lock = threading.Lock()


@app.put("/api/layout")
def put_layout(data: dict = Body(...), user=Depends(auth.require_admin)):
    """Lưu sơ đồ mới và áp dụng ngay, không cần khởi động lại server."""
    global layout, state, engine
    errors, warnings = layout_mod.validate(data)
    if errors:
        raise HTTPException(400, "Sơ đồ chưa hợp lệ: " + "; ".join(errors))
    with _reload_lock:
        new_layout = Layout(data=layout_mod.save(data))
        engine.stop(wait=True)  # để luồng nhận diện cũ không ghi vào state cũ nữa
        old = state
        with old.lock:
            # ô bị xóa mà còn xe: đóng phiên đỗ để không treo phiên mãi
            for sid in old.layout.slot_ids:
                if sid not in new_layout.slots and sid in old.open_session:
                    old._on_left(sid)
            old.listeners.clear()
        layout = new_layout
        state = LotState(new_layout)
        state.listeners.append(on_state_event)
        engine = DetectionEngine(new_layout, state, source, make_detector(new_layout, detector_sel))
        engine.start()
    state.log("info", "layout", f"Quản lý {user['sub']} cập nhật sơ đồ bãi ({len(layout.slot_ids)} ô)")
    hub.threadsafe(hub.to_dash, {"type": "layout"})
    hub.threadsafe(hub.to_pi, pi_layout_msg())
    hub.threadsafe(push_state)
    return {"ok": True, "warnings": warnings, "layout": layout.public()}


@app.get("/api/layout/presets")
def get_presets(user=Depends(auth.require_admin)):
    return layout_mod.list_presets()


@app.post("/api/layout/presets")
def add_preset(body: dict = Body(...), user=Depends(auth.require_admin)):
    """Lưu một sơ đồ (thường là sơ đồ đang dùng) thành mẫu để khôi phục lại sau."""
    if not isinstance(body.get("layout"), dict):
        raise HTTPException(400, "Thiếu sơ đồ")
    try:
        p = layout_mod.save_preset(body.get("name"), body["layout"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    state.log("info", "layout", f"Quản lý {user['sub']} lưu mẫu sơ đồ \"{p['name']}\"")
    return p


@app.delete("/api/layout/presets/{pid}")
def remove_preset(pid: str, user=Depends(auth.require_admin)):
    try:
        layout_mod.delete_preset(pid)
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, "Không có mẫu này")
    except PermissionError as e:
        raise HTTPException(403, str(e))
    return {"ok": True}


@app.get("/api/camera/raw.jpg")
def camera_raw(user=Depends(auth.require_admin)):
    """Khung hình gốc (không vẽ ROI) để vẽ vùng ô; mất camera thì dùng ảnh nền đã chụp."""
    frame, _ = source.get()
    if frame is None and config.REFERENCE_PATH.exists():
        frame = cv2.imread(str(config.REFERENCE_PATH))
    if frame is None:
        raise HTTPException(503, "Chưa có khung hình từ camera")
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
    return Response(buf.tobytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


def _raw_jpeg():
    frame, _ = source.get()
    if frame is None and config.REFERENCE_PATH.exists():
        frame = cv2.imread(str(config.REFERENCE_PATH))
    if frame is None:
        return None
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return buf.tobytes() if ok else None


@app.get("/api/camera/raw-stream")
async def camera_raw_stream(user=Depends(auth.require_admin)):
    """Luồng MJPEG khung hình gốc (không vẽ ROI) để vừa xem camera trực tiếp vừa chỉnh vùng ô."""
    async def gen():
        while True:
            jpg = await asyncio.get_running_loop().run_in_executor(None, _raw_jpeg)
            if jpg:
                yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"
            await asyncio.sleep(0.12)
    return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame",
                             headers={"Cache-Control": "no-store"})


@app.get("/api/state")
def get_state(user=Depends(auth.current_user)):
    return full_state()


@app.get("/api/events")
def get_events(limit: int = 40, user=Depends(auth.current_user)):
    return db.query("SELECT * FROM events ORDER BY id DESC LIMIT ?", (min(limit, 200),))


@app.get("/api/stats/overview")
def get_overview(user=Depends(auth.current_user)):
    return stats.overview()


@app.get("/api/history")
def get_history(page: int = 1, size: int = 15, slot: int = 0, status: str = "",
                date_from: str = "", date_to: str = "", user=Depends(auth.current_user)):
    return stats.history(max(page, 1), min(size, 100), slot or None, status, date_from, date_to)


@app.post("/api/history/reset")
def reset_history(user=Depends(auth.require_admin)):
    """Xóa lịch sử đỗ xe: các lượt đỗ đã rời ô. Giữ lượt ĐANG đỗ (ô đang có xe vẫn tính giờ, tính phí tiếp)."""
    n = db.one("SELECT COUNT(*) c FROM sessions WHERE exit_at IS NOT NULL")["c"]
    db.execute("DELETE FROM sessions WHERE exit_at IS NOT NULL")
    state.log("warn", "history_reset", f"Quản lý {user['sub']} xóa lịch sử đỗ xe: {n} lượt đỗ")
    return {"ok": True, "sessions": n}


@app.get("/api/history/export.csv")
def export_csv(slot: int = 0, status: str = "", date_from: str = "", date_to: str = "",
               user=Depends(auth.current_user)):
    data = stats.history(1, 100000, slot or None, status, date_from, date_to)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "o_do", "bien_so", "gio_vao", "gio_ra", "thoi_gian_giay", "phi_vnd", "nguon"])
    for r in data["items"]:
        w.writerow([r["id"], r["slot_id"], pretty(r.get("plate")) if r.get("plate") else "", r["entry_at"], r["exit_at"] or "", r["duration_s"] or "",
                    r["fee"] or "", r["source"]])
    return Response("﻿" + buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=lich-su-do-xe.csv"})


# ----------------------------------------------------------------- điều khiển (admin)
class OverrideBody(BaseModel):
    mode: str  # occupied | free | auto


@app.post("/api/slots/{sid}/override")
def override_slot(sid: int, body: OverrideBody, user=Depends(auth.require_admin)):
    if sid not in layout.slots:
        raise HTTPException(404, "Không có ô này")
    val = {"occupied": True, "free": False, "auto": None}.get(body.mode)
    if body.mode not in ("occupied", "free", "auto"):
        raise HTTPException(400, "mode không hợp lệ")
    state.set_override(sid, val)
    state.log("info", "override", f"Quản lý đặt tay ô {layout.label(sid)} = {body.mode}", sid)
    return {"ok": True}


class BarrierBody(BaseModel):
    gate: str   # in | out
    action: str  # open | close


@app.post("/api/devices/barrier")
async def barrier(body: BarrierBody, user=Depends(auth.require_admin)):
    if body.gate not in ("in", "out") or body.action not in ("open", "close"):
        raise HTTPException(400, "Tham số không hợp lệ")
    ok = await hub.to_pi({"type": "command", "cmd": f"{body.action}_barrier", "gate": body.gate})
    if not ok:
        raise HTTPException(503, "Raspberry Pi đang offline")
    state.log("info", "barrier", f"Quản lý {body.action} rào {'vào' if body.gate == 'in' else 'ra'} bằng tay")
    return {"ok": True}


@app.post("/api/detector/reference")
def capture_reference(user=Depends(auth.require_admin)):
    if not engine.capture_reference():
        raise HTTPException(503, "Chưa có khung hình từ camera")
    state.log("info", "reference", "Đã chụp ảnh nền bãi trống")
    return {"ok": True}


@app.get("/api/detector/models")
def detector_models(user=Depends(auth.current_user)):
    return {"current": detector_sel, "models": list_models()}


class DetectorBody(BaseModel):
    kind: str                       # classifier | yolo | background | none
    model: str | None = None        # đường dẫn trong danh sách /api/detector/models
    threshold: float | None = None  # chỉ cho classifier; None = ngưỡng lưu lúc huấn luyện


@app.put("/api/detector")
def set_detector(body: DetectorBody, user=Depends(auth.require_admin)):
    """Đổi bộ nhận diện / mô hình khi đang chạy; tải thử mô hình mới trước, lỗi thì giữ nguyên bộ cũ."""
    global engine, detector_sel
    if body.kind not in KINDS:
        raise HTTPException(400, "Loại bộ nhận diện không hợp lệ")
    if body.threshold is not None and not 0 < body.threshold < 1:
        raise HTTPException(400, "Ngưỡng phải nằm trong khoảng 0–1")
    if body.kind in ("classifier", "yolo") and not any(
            m["kind"] == body.kind and m["model"] == body.model for m in list_models()):
        raise HTTPException(400, f"Không tìm thấy mô hình {body.model}")
    sel = {"kind": body.kind,
           "model": body.model if body.kind in ("classifier", "yolo") else None,
           "threshold": body.threshold if body.kind == "classifier" else None}
    with _reload_lock:
        made = make_detector(layout, sel)
        if sel["kind"] != "none" and made[0] is None:
            raise HTTPException(400, made[1])
        engine.stop(wait=True)
        engine = DetectionEngine(layout, state, source, made)
        engine.start()
        detector_sel = sel
        save_selection(sel)
    name = {"classifier": "mô hình phân loại", "yolo": "YOLO", "background": "so sánh ảnh nền"}.get(sel["kind"], "tắt")
    extra = f" {sel['model']}" if sel["model"] else ""
    if sel["kind"] == "classifier":
        extra += f", ngưỡng {engine.detector.threshold:.2f}"
    state.log("info", "detector", f"Quản lý {user['sub']} đổi bộ nhận diện: {name}{extra}")
    hub.threadsafe(push_state)
    return {"ok": True, "current": sel}


@app.get("/api/devices")
def get_devices(user=Depends(auth.current_user)):
    return device_info()


# ----------------------------------------------------------------- video
def _statuses():
    return {s: state.status_of(s) for s in layout.slot_ids}


def _annotated_jpeg():
    frame, _ = source.get()
    img = render_frame(frame, layout, _statuses(), list(engine.boxes), engine.name)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 75])
    return buf.tobytes() if ok else b""


@app.get("/api/snapshot.jpg")
def snapshot(user=Depends(auth.current_user)):
    return Response(_annotated_jpeg(), media_type="image/jpeg")


@app.get("/api/stream")
async def stream(user=Depends(auth.current_user)):
    async def gen():
        while True:
            jpg = await asyncio.get_running_loop().run_in_executor(None, _annotated_jpeg)
            yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"
            await asyncio.sleep(0.1)
    return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame")


# ----------------------------------------------------------------- WebSocket
@app.websocket("/ws/dashboard")
async def ws_dashboard(ws: WebSocket, token: str = Query(default="")):
    if not auth.user_from_token(token):
        await ws.close(code=4401)
        return
    await ws.accept()
    hub.dash.add(ws)
    try:
        await ws.send_json({"type": "state", "data": full_state()})
        while True:
            await ws.receive_text()  # chỉ để phát hiện ngắt kết nối
    except WebSocketDisconnect:
        pass
    finally:
        hub.dash.discard(ws)


@app.websocket("/ws/pi")
async def ws_pi(ws: WebSocket):
    """Kênh Pi: TLS (wss) + bắt tay HMAC hai chiều + mọi tin được ký. Xem app/secure_channel.py."""
    global pi_pending
    ip = ws.client.host if ws.client else "?"
    tls = ws.url.scheme == "wss"
    if pi_guard.is_blocked(ip) or pi_pending >= config.PI_MAX_PENDING:
        await ws.close(code=4429)  # IP đang bị chặn / quá nhiều kết nối đang bắt tay
        return
    if config.PI_REQUIRE_TLS and not tls and not _is_loopback(ip):
        pi_guard.fail(ip)
        state.log("warn", "security", f"Từ chối kết nối Pi KHÔNG mã hóa (ws://) từ {ip} — Pi phải dùng wss://")
        await ws.close(code=4426)
        return
    pi_pending += 1
    try:
        await ws.accept()
        conn = await pi_handshake(ws, ip, tls)
    finally:
        pi_pending -= 1
    if not conn:
        return

    # chỉ thay Pi cũ khi kết nối mới ĐÃ xác thực -> kẻ không có khóa không thể đá Pi thật ra
    old, hub.pi = hub.pi, conn
    if old:
        await old.close(4409)
    hub.pi_info = {"ip": ip, "device": conn.device, "tls": tls, "auth": "HMAC-SHA256"}
    hub.pi_seen = time.time()
    state.log("info", "pi_online", f"Raspberry Pi '{conn.device}' kết nối ({ip}, "
                                   f"{'TLS' if tls else 'KHÔNG mã hóa'}, đã xác thực HMAC)")
    try:
        await conn.send(pi_layout_msg())
        await conn.send(pi_state_msg())
        await hub.to_dash({"type": "state", "data": full_state()})
        while True:
            raw = await ws.receive_json()
            try:
                msg = conn.sess.open(raw)
            except sc.SecurityError as e:
                state.log("warn", "security", f"Gói tin từ Pi ({ip}) bị từ chối: {e} — ngắt kết nối")
                await conn.close(4400)
                break
            hub.pi_seen = time.time()
            await handle_pi_message(conn, msg, ip)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print("[pi] lỗi:", e)
    finally:
        if hub.pi is conn:
            hub.pi = None
            state.log("warn", "pi_offline", "Raspberry Pi mất kết nối")
            await hub.to_dash({"type": "state", "data": full_state()})


async def pi_handshake(ws, ip, tls):
    """Challenge-response. Đúng khóa -> PiConn, sai -> ghi nhật ký, đếm lần sai, đóng kết nối, trả None."""
    nonce = sc.new_nonce()
    msg = None
    try:
        await ws.send_json(sc.challenge(nonce))
        msg = await asyncio.wait_for(ws.receive_json(), timeout=config.PI_AUTH_TIMEOUT)
    except Exception:  # hết giờ / ngắt kết nối / không phải JSON
        pass
    device = sc.check_auth(config.PI_KEY, nonce, msg)
    if not device:
        blocked = pi_guard.fail(ip)
        state.log("warn", "security", f"Xác thực Pi THẤT BẠI từ {ip} (sai khóa hoặc sai giao thức)"
                                      + (f" — chặn IP này {AuthGuard.BLOCK // 60} phút" if blocked else ""))
        try:
            await ws.close(code=4401)
        except Exception:
            pass
        return None
    pi_guard.ok(ip)
    cnonce = msg["cnonce"]
    await ws.send_json(sc.auth_ok(config.PI_KEY, nonce, cnonce, device))
    sess = sc.Session(sc.session_key(config.PI_KEY, nonce, cnonce), send_dir="srv", recv_dir="pi")
    return PiConn(ws, sess, ip, device, tls)


async def handle_pi_message(conn, msg, ip):
    t = msg.get("type")
    if t == "hello":
        hub.pi_info.update({"version": msg.get("version"), "barrier": msg.get("barrier"),
                            "stream_port": msg.get("stream_port")})
        if config.VIDEO_SOURCE == "auto" and msg.get("stream_port"):
            source.set_source(f"http://{ip}:{msg['stream_port']}/stream.mjpg")
    elif t == "arrive":
        # quét biển số có thể kéo dài -> chạy riêng, không chặn các tin khác của Pi (telemetry, cancel, cổng còn lại)
        asyncio.create_task(process_arrival(conn, msg.get("gate"), msg.get("timeout")))
    elif t == "cancel":
        # cảm biến không còn thấy xe ở cổng vài giây -> dừng quét (ESP32 thôi chụp, tắt flash)
        plates.cancel("in" if msg.get("gate") == "in" else "out")
    elif t == "telemetry":
        hub.pi_telemetry = msg.get("data", {})
    elif t == "log":
        state.log(msg.get("level", "info"), "pi", msg.get("message", ""))


async def process_arrival(conn, gate, pi_timeout=None):
    gate = "in" if gate == "in" else "out"
    t0 = time.time()
    read = None
    if plates.enabled:
        # trả lời trước khi Pi hết kiên nhẫn (Pi quá hạn sẽ tự chuyển chế độ offline).
        # budget gồm cả chờ lượt camera (cổng kia đang đọc) + nhận diện từng khung của luồng ESP32-CAM
        # quét liên tục tới khi chốt được biển / Pi báo xe đã đi (cancel) / hết giờ
        budget = max(0.8, min(config.PLATE_SCAN_MAX_S, float(pi_timeout or 3.0) - 1.0))
        read = await asyncio.get_running_loop().run_in_executor(None, plates.read, gate, budget)
    if read and read.get("cancelled"):
        # xe lùi đi / không còn ở cổng: không cấp ô, không tính lượt, chỉ báo Pi và ghi nhật ký
        ms = int((time.time() - t0) * 1000)
        body = {"type": "entry_result" if gate == "in" else "exit_result", "allowed": False, "cancelled": True,
                "screen": {"title": "Đã hủy", "lines": []}, "timing": {**(read.get("timing") or {}), "total_ms": ms}}
        try:
            await conn.send(body)
        except Exception:
            pass
        state.log("info", "gate_cancel", f"Cổng {'vào' if gate == 'in' else 'ra'}: xe rời đi khi chưa đọc được biển "
                                         f"— dừng quét sau {ms / 1000:.1f} s ({(read.get('timing') or {}).get('frames', 0)} ảnh)")
        return
    if gate == "in":
        res = state.handle_entry(read)
        body = {"type": "entry_result", **res}
    else:
        res = with_pay_qr(state.handle_exit(read))
        body = {"type": "exit_result", **res}
    timing = {**((read or {}).get("timing") or {}), "total_ms": int((time.time() - t0) * 1000)}
    body["timing"] = timing
    try:
        await conn.send(body)
    except Exception as e:
        print("[pi] không gửi được kết quả cổng:", e)
    _log_timing(gate, read, res, timing)


def with_pay_qr(res):
    """Xe phải trả tiền ở cổng ra: gửi kèm mã VietQR (ma trận điểm) để Pi hiện trên màn TFT cho tài xế tự quét."""
    if res.get("reason") != "payment" or not res.get("visit_id"):
        return res
    cfg = payments.load()
    if not payments.ready(cfg):
        return res   # chưa cài tài khoản nhận tiền: màn Pi chỉ hiện số tiền
    v = db.one("SELECT * FROM visits WHERE id=?", (res["visit_id"],))
    if not v:
        return res
    try:
        payload = payments.vietqr_payload(cfg["bank_bin"], cfg["account_no"], v["fee"], payments.memo(cfg, v))
        return {**res, "qr": payments.qr_rows(payload),
                "bank": f"{payments.bank_name(cfg['bank_bin'])} {cfg['account_no']}".strip()}
    except Exception as e:   # thiếu segno... -> vẫn báo số tiền, chỉ không có QR trên màn Pi
        print("[pay] không tạo được QR cho màn TFT:", e)
        return res


def _log_timing(gate, read, res, t):
    """Ghi thời gian từng bước của một lượt xe vào nhật ký để biết chậm ở đâu (chụp ảnh / nhận diện / xử lý)."""
    if read and read.get("read_id"):
        db.execute("UPDATE plate_reads SET total_ms=? WHERE id=?", (t["total_ms"], read["read_id"]))
    parts = [f"tổng {t['total_ms']} ms"]
    if t.get("wait_ms", 0) > 50:
        parts.append(f"chờ cổng kia {t['wait_ms']} ms")
    if "read_ms" in t:
        parts.append(f"đọc biển {t['read_ms']} ms = {t['frames']} ảnh (lấy ảnh {t['capture_ms']} ms, "
                     f"nhận diện {t['detect_ms']} ms{', có flash' if t.get('flash') else ''})")
        if t.get("per_frame"):
            parts.append("từng ảnh: " + " | ".join(p or "không thấy" for p in t["per_frame"]))
    who = (read or {}).get("display") or (read or {}).get("guess") or "không rõ biển"
    verdict = "cho qua" if res.get("allowed") else ("chờ thanh toán" if res.get("reason") == "payment" else "từ chối")
    msg = f"Cổng {'vào' if gate == 'in' else 'ra'}: {who}, {verdict} — " + ", ".join(parts)
    print("[timing]", msg)
    state.log("warn" if t["total_ms"] > 10000 else "info", "timing", msg)


# ----------------------------------------------------------------- biển số / lượt xe
class PlateCamBody(BaseModel):
    url: str = ""
    key: str = ""
    roi: dict
    flash: int = 0


def _check_roi(roi):
    out = {}
    for g in ("in", "out"):
        r = roi.get(g)
        if not (isinstance(r, list) and len(r) == 4 and all(isinstance(v, (int, float)) and 0 <= v <= 1 for v in r)):
            raise HTTPException(400, f"ROI cổng {g} phải là [x1, y1, x2, y2] trong khoảng 0–1")
        if abs(r[2] - r[0]) < 0.05 or abs(r[3] - r[1]) < 0.05:
            raise HTTPException(400, f"ROI cổng {g} quá nhỏ")
        out[g] = [round(float(v), 4) for v in r]
    return out


@app.get("/api/plate-cam")
def plate_cam(user=Depends(auth.current_user)):
    cfg = dict(plates.cam.cfg)
    cfg["key"] = "••••" if cfg.get("key") else ""  # không trả khóa về trình duyệt
    return {"config": cfg, "status": plates.status(), "model": plates.model_info(),
            "thresholds": dict(plate_mod.AI), "default_thresholds": plate_mod.AI_DEFAULT}


class PlateAiBody(BaseModel):
    det_conf: float
    min_conf: float


@app.put("/api/plate-ai")
def put_plate_ai(body: PlateAiBody, user=Depends(auth.require_admin)):
    for name, v in (("Ngưỡng tìm biển", body.det_conf), ("Ngưỡng chấp nhận kết quả", body.min_conf)):
        if not 0.05 <= v <= 0.95:
            raise HTTPException(400, f"{name} phải trong khoảng 0.05–0.95")
    old = dict(plate_mod.AI)
    plate_mod.set_ai({"det_conf": round(body.det_conf, 2), "min_conf": round(body.min_conf, 2)})
    state.log("info", "plate_model", f"Quản lý {user['sub']} đổi ngưỡng biển số: tìm biển {old['det_conf']:.2f} -> "
                                     f"{body.det_conf:.2f}, chấp nhận {old['min_conf']:.2f} -> {body.min_conf:.2f}")
    return {"ok": True, "thresholds": dict(plate_mod.AI)}


@app.put("/api/plate-cam")
def put_plate_cam(body: PlateCamBody, user=Depends(auth.require_admin)):
    url = body.url.strip()
    if url and not (url.startswith(("http://", "https://")) or Path(url).exists()):
        raise HTTPException(400, "URL phải là http://<ip-esp32> (hoặc đường dẫn ảnh/thư mục có thật để chạy thử)")
    if not 0 <= body.flash <= 255:
        raise HTTPException(400, "Độ sáng flash phải trong khoảng 0–255")
    cfg = {"url": url, "roi": _check_roi(body.roi), "flash": body.flash,
           "key": plates.cam.cfg.get("key", "") if body.key == "••••" else body.key.strip()}
    save_cam(cfg)
    plates.cam.configure(cfg)
    state.log("info", "plate_cam", f"Quản lý {user['sub']} cập nhật camera biển số ({url or 'tắt'})")
    hub.threadsafe(push_state)
    return {"ok": True}


@app.get("/api/plate-cam/snapshot.jpg")
def plate_cam_snapshot(user=Depends(auth.current_user)):
    """Ảnh hiện tại của ESP32-CAM, vẽ vùng cổng vào (xanh) / cổng ra (đỏ) để căn chỉnh."""
    img = plates.cam.grab(timeout=2.0)
    if img is None:
        img = plates.cam.last_frame
    if img is None:
        raise HTTPException(503, f"Không lấy được ảnh: {plates.cam.error}")
    img = img.copy()
    h, w = img.shape[:2]
    for g, color in (("in", (248, 189, 56)), ("out", (113, 113, 248))):
        r = (plates.cam.cfg.get("roi") or {}).get(g)
        if r:
            cv2.rectangle(img, (int(r[0] * w), int(r[1] * h)), (int(r[2] * w), int(r[3] * h)), color, 2)
            cv2.putText(img, "VAO" if g == "in" else "RA", (int(r[0] * w) + 6, int(r[1] * h) + 24),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return Response(buf.tobytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


class GateBody(BaseModel):
    gate: str


@app.post("/api/plate-cam/test")
def plate_cam_test(body: GateBody, user=Depends(auth.require_admin)):
    """Đọc thử biển số ở một cổng (không mở rào, không ghi lượt xe)."""
    if body.gate not in ("in", "out"):
        raise HTTPException(400, "gate phải là in hoặc out")
    return plates.read(body.gate)


@app.get("/api/plate-cam/stream")
async def plate_cam_stream(user=Depends(auth.current_user)):
    """Luồng trực tiếp ESP32-CAM cho trang thu phí. Server chỉ mở luồng của ESP32 khi có người xem (hoặc đang quét
    biển) và đóng sau khi trình duyệt rời trang — ESP32 không phải phát liên tục."""
    if not plates.cam.is_esp():
        raise HTTPException(400, "Camera biển số chưa cấu hình là ESP32-CAM (http://<ip>)")
    st = plates.cam.stream
    loop = asyncio.get_running_loop()

    async def gen():
        st.hold("view")
        try:
            seq = 0
            while True:
                seq2, jpg = await loop.run_in_executor(None, st.wait_frame, seq, 1.0)
                if jpg is None:
                    await asyncio.sleep(0.2)
                    continue
                seq = seq2
                yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"
        finally:
            st.drop("view")
    return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame",
                             headers={"Cache-Control": "no-store"})


@app.post("/api/plate-cam/reload-model")
def plate_reload(user=Depends(auth.require_admin)):
    m = plates.reload_model()
    if not m.ready:
        raise HTTPException(400, m.error)
    state.log("info", "plate_model", f"Quản lý {user['sub']} nạp lại mô hình biển số")
    return {"ok": True}


@app.get("/api/plates/img/{day}/{name}")
def plate_image(day: str, name: str, user=Depends(auth.current_user)):
    f = (config.PLATE_IMG_DIR / day / name).resolve()
    if not f.is_relative_to(config.PLATE_IMG_DIR.resolve()) or not f.is_file():
        raise HTTPException(404, "Không có ảnh")
    return FileResponse(f, media_type="image/jpeg")


@app.get("/api/visits")
def get_visits(page: int = 1, size: int = 15, status: str = "", q: str = "",
               date_from: str = "", date_to: str = "", user=Depends(auth.current_user)):
    where, params = ["1=1"], []
    if status in ("inside", "paying", "done"):
        where.append("status=?")
        params.append(status)
    if clean(q):
        where.append("plate LIKE ?")
        params.append(f"%{clean(q)}%")
    if date_from:
        where.append("entry_at >= ?")
        params.append(date_from)
    if date_to:
        where.append("entry_at < date(?, '+1 day')")
        params.append(date_to)
    w = " AND ".join(where)
    size = min(max(size, 1), 100)
    # doanh thu chỉ tính lượt đã ra (lượt đang chờ thanh toán đã có phí nhưng chưa thu)
    tot = db.one(f"SELECT COUNT(*) c, COALESCE(SUM(CASE WHEN status='done' THEN fee END),0) s FROM visits WHERE {w}",
                 params)
    inside = db.one("SELECT COUNT(*) c FROM visits WHERE status IN ('inside','paying')")["c"]
    rows = db.query(f"SELECT * FROM visits WHERE {w} ORDER BY id DESC LIMIT ? OFFSET ?",
                    params + [size, (max(page, 1) - 1) * size])
    now = time.time()
    for r in rows:
        r["display"] = pretty(r["plate"])
        if r["status"] == "inside":   # phí tạm tính nếu xe ra lúc này
            r["est_duration_s"] = max(0, int(now - datetime.fromisoformat(r["entry_at"]).timestamp()))
            r["est_fee"] = calc_fee(r["est_duration_s"])
    return {"items": rows, "total": tot["c"], "revenue": tot["s"], "inside": inside}


@app.get("/api/plate-reads")
def get_plate_reads(limit: int = 20, user=Depends(auth.current_user)):
    rows = db.query("SELECT * FROM plate_reads ORDER BY id DESC LIMIT ?", (min(limit, 100),))
    for r in rows:
        r["display"] = pretty(r["plate"]) if r["plate"] else None
    return rows


@app.post("/api/visits/reset")
def reset_visits(user=Depends(auth.require_admin)):
    """Xóa lịch sử ra vào: các lượt đã ra, mọi lần đọc biển và ảnh bằng chứng của chúng.
    Giữ lại lượt xe ĐANG trong bãi (để cổng ra còn khớp biển, tính phí)."""
    # xe đang trong bãi / đang chờ thanh toán ở cổng ra: giữ lượt + ảnh
    keep = {p for r in db.query("SELECT entry_img, exit_img FROM visits WHERE status!='done'")
            for p in (r["entry_img"], r["exit_img"]) if p}
    n_visits = db.one("SELECT COUNT(*) c FROM visits WHERE status='done'")["c"]
    n_reads = db.one("SELECT COUNT(*) c FROM plate_reads")["c"]
    db.execute("UPDATE sessions SET visit_id=NULL WHERE visit_id IN (SELECT id FROM visits WHERE status='done')")
    db.execute("DELETE FROM visits WHERE status='done'")
    db.execute("DELETE FROM plate_reads")
    n_img = 0
    root = config.PLATE_IMG_DIR
    if root.exists():
        for f in root.glob("*/*.jpg"):
            if f"{f.parent.name}/{f.name}" not in keep:
                try:
                    f.unlink()
                    n_img += 1
                except OSError:
                    pass
        for d in root.iterdir():
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
    plates.recent.clear()
    state.log("warn", "history_reset", f"Quản lý {user['sub']} xóa lịch sử ra vào: {n_visits} lượt, "
                                       f"{n_reads} lần đọc biển, {n_img} ảnh")
    return {"ok": True, "visits": n_visits, "reads": n_reads, "images": n_img}


class PlateBody(BaseModel):
    plate: str


def _manual_plate(text):
    p = clean(text)
    if not is_valid(p):
        raise HTTPException(400, f"Biển số '{text}' không đúng định dạng Việt Nam (vd. 51G-123.45, 59-X1 234.56)")
    return p


@app.post("/api/visits/manual-entry")
async def manual_entry(body: PlateBody, user=Depends(auth.require_admin)):
    """Bảo vệ/quản lý nhập tay biển số khi camera không đọc được: ghi lượt vào, cấp ô và mở rào vào."""
    plate = _manual_plate(body.plate)
    read = {"plate": plate, "display": pretty(plate), "conf": 1.0, "reason": f"nhập tay bởi {user['sub']}",
            "image": (plates.recent[0].get("image") if plates.recent and plates.recent[0]["gate"] == "in" else None)}
    res = state.handle_entry(read, mode="manual")
    if not res["allowed"]:
        raise HTTPException(409, " ".join([res["screen"]["title"], *res["screen"]["lines"]]))
    sent = await hub.to_pi({"type": "command", "cmd": "gate_result", "gate": "in", "result": res})
    return {"ok": True, "pi": sent, "slot": res.get("label")}


@app.post("/api/visits/manual-exit")
async def manual_exit(body: PlateBody, user=Depends(auth.require_admin)):
    """Nhập tay biển số ở cổng ra: phải khớp một lượt trong bãi, tính phí và mở rào ra."""
    plate = _manual_plate(body.plate)
    read = {"plate": plate, "display": pretty(plate), "conf": 1.0, "reason": f"nhập tay bởi {user['sub']}",
            "image": (plates.recent[0].get("image") if plates.recent and plates.recent[0]["gate"] == "out" else None)}
    res = with_pay_qr(state.handle_exit(read, mode="manual"))
    if not res["allowed"] and res.get("reason") != "payment":
        raise HTTPException(409, f"Không có xe {pretty(plate)} trong bãi")
    # PAY_REQUIRED=1: lượt chuyển sang chờ thanh toán (rào vẫn đóng), mở rào ở trang Thu phí
    sent = await hub.to_pi({"type": "command", "cmd": "gate_result", "gate": "out", "result": res})
    return {"ok": True, "pi": sent, "fee": res.get("fee"), "payment": res.get("reason") == "payment"}


@app.post("/api/visits/{vid}/checkout")
async def checkout_visit(vid: int, user=Depends(auth.require_admin)):
    """Đóng một lượt xe bằng tay (xe đã ra mà không qua camera, hoặc lượt bị treo)."""
    v = db.one("SELECT * FROM visits WHERE id=?", (vid,))
    if not v:
        raise HTTPException(404, "Không có lượt xe này")
    if v["status"] == "done":
        raise HTTPException(409, "Lượt xe đã kết thúc")
    fee, dur = state.close_visit(v, None, "manual")
    state._emit("payment", {"visit_id": vid})
    state.log("info", "gate_out", f"Quản lý {user['sub']} kết thúc lượt xe {pretty(v['plate'])}, "
                                  f"gửi {dur // 60} phút, phí {fee:,}đ")
    return {"ok": True, "fee": fee}


@app.put("/api/visits/{vid}")
def edit_visit(vid: int, body: PlateBody, user=Depends(auth.require_admin)):
    """Sửa biển số đọc sai (để lúc ra so khớp đúng)."""
    plate = _manual_plate(body.plate)
    v = db.one("SELECT * FROM visits WHERE id=?", (vid,))
    if not v:
        raise HTTPException(404, "Không có lượt xe này")
    if v["status"] == "inside" and plate != v["plate"] and state.inside_visit(plate, exact_only=True):
        raise HTTPException(409, f"Xe {pretty(plate)} đã có một lượt khác trong bãi")
    db.execute("UPDATE visits SET plate=?, note=? WHERE id=?",
               (plate, f"sửa từ {v['plate']} bởi {user['sub']}", vid))
    db.execute("UPDATE sessions SET plate=? WHERE visit_id=?", (plate, vid))
    state.log("info", "plate_edit", f"Quản lý {user['sub']} sửa biển số {pretty(v['plate'])} -> {pretty(plate)}")
    return {"ok": True}


# ----------------------------------------------------------------- thu phí ở cổng ra (app/payments.py)
def _visit_out(r):
    r["display"] = pretty(r["plate"])
    return r


@app.get("/api/payments")
def get_payments(user=Depends(auth.current_user)):
    """Phần thu phí ở trang Xe ra vào: xe đang chờ trả tiền ở cổng ra + tổng thu hôm nay."""
    cfg = payments.load()
    pending = [_visit_out(r) for r in db.query("SELECT * FROM visits WHERE status='paying' ORDER BY exit_req_at")]
    for r in pending:
        r["memo"] = payments.memo(cfg, r)
    # "hôm nay" theo giờ máy chủ: so sánh theo ngày địa phương của exit_at (lưu UTC)
    today = db.query("SELECT COALESCE(pay_method,'') m, COUNT(*) c, COALESCE(SUM(fee),0) s FROM visits "
                     "WHERE status='done' AND date(exit_at, 'localtime') = date('now', 'localtime') GROUP BY m")
    return {"required": config.PAY_REQUIRED, "pending": pending,
            "today": {r["m"] or "auto": {"count": r["c"], "total": r["s"]} for r in today},
            "bank": {"ready": payments.ready(cfg), "name": payments.bank_name(cfg["bank_bin"]),
                     "account_no": cfg["account_no"], "account_name": cfg["account_name"]},
            "pi_online": hub.pi is not None}


@app.get("/api/payments/config")
def get_payment_config(user=Depends(auth.current_user)):
    return {"config": payments.load(), "banks": payments.BANKS}


@app.put("/api/payments/config")
def put_payment_config(body: dict = Body(...), user=Depends(auth.require_admin)):
    try:
        cfg = payments.validate(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    payments.save(cfg)
    state.log("info", "payment_cfg", f"Quản lý {user['sub']} đổi tài khoản nhận tiền: "
                                     f"{payments.bank_name(cfg['bank_bin'])} ···{cfg['account_no'][-4:]}")
    hub.threadsafe(hub.to_dash, {"type": "payment", "data": {}})
    return {"ok": True, "config": cfg}


@app.get("/api/payments/{vid}/qr.svg")
def payment_qr(vid: int, user=Depends(auth.current_user)):
    """Mã VietQR cho đúng lượt xe: số tiền + nội dung có mã lượt và biển số (để đối chiếu khi tiền về)."""
    cfg = payments.load()
    if not payments.ready(cfg):
        raise HTTPException(409, "Chưa cài tài khoản nhận tiền")
    v = db.one("SELECT * FROM visits WHERE id=?", (vid,))
    if not v or v["status"] != "paying":
        raise HTTPException(404, "Lượt xe không ở trạng thái chờ thanh toán")
    payload = payments.vietqr_payload(cfg["bank_bin"], cfg["account_no"], v["fee"], payments.memo(cfg, v))
    try:
        svg = payments.qr_svg(payload)
    except ImportError:
        raise HTTPException(500, "Thiếu thư viện tạo QR: chạy  pip install segno  rồi khởi động lại server")
    return Response(svg, media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


class PayBody(BaseModel):
    method: str   # transfer | cash


@app.post("/api/payments/{vid}/confirm")
async def confirm_payment(vid: int, body: PayBody, user=Depends(auth.current_user)):
    """Nhân viên thu ngân (cả tài khoản nhân viên) xác nhận đã nhận tiền -> kết thúc lượt, mở rào cổng ra."""
    if body.method not in payments.METHODS:
        raise HTTPException(400, "Hình thức thanh toán không hợp lệ")
    try:
        res = state.confirm_payment(vid, body.method, user["sub"])
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))
    sent = await hub.to_pi({"type": "command", "cmd": "gate_result", "gate": "out", "result": res})
    if not sent:
        state.log("warn", "barrier", f"Đã thu tiền xe {pretty(res['plate'])} nhưng Raspberry Pi offline — mở rào bằng tay")
    return {"ok": True, "pi": sent, "fee": res["fee"]}


@app.post("/api/payments/{vid}/cancel")
async def cancel_payment(vid: int, user=Depends(auth.current_user)):
    try:
        state.cancel_payment(vid, user["sub"])
    except ValueError as e:
        raise HTTPException(409, str(e))
    # gỡ mã QR trên màn TFT cổng ra, rào vẫn đóng
    await hub.to_pi({"type": "command", "cmd": "gate_result", "gate": "out",
                     "result": {"allowed": False, "reason": "pay_cancel",
                                "screen": {"title": "DA HUY", "lines": ["Lien he bao ve"]}}})
    return {"ok": True}


# ----------------------------------------------------------------- giao diện React (sau khi build)
if config.WEB_DIST.exists():
    app.mount("/assets", StaticFiles(directory=config.WEB_DIST / "assets"), name="assets")

    @app.get("/{path:path}")
    def spa(path: str):
        if path.startswith("api/"):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        f = config.WEB_DIST / path
        return FileResponse(f if path and f.is_file() else config.WEB_DIST / "index.html")
else:
    @app.get("/")
    def root():
        return {"message": "API đang chạy. Chạy giao diện: cd web && npm install && npm run dev"}
