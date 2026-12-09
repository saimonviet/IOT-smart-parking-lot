"""Nhận diện biển số xe (ALPR) bằng một ESP32-CAM nhìn cả cổng vào và cổng ra.

Luồng xử lý khi Pi báo "có xe ở cổng":
  1. Mở luồng MJPEG của ESP32-CAM (http://<ip>:81/stream) — camera đặt cố định ở chỗ quét biển, không xoay —
     lấy lần lượt từng khung mới (luồng lỗi thì chụp từng ảnh qua /capture). Quét xong thì đóng luồng.
  2. Cắt vùng ảnh của cổng đó (ROI cổng vào / cổng ra trong data/plate_cam.json) — một camera nhìn cả hai làn.
  3. Phát hiện biển số (YOLO, models/plate_det.pt) -> cắt biển -> đọc ký tự (CRNN-CTC, models/plate_ocr.pt).
  4. Chuẩn hóa theo định dạng biển Việt Nam, bỏ phiếu giữa các ảnh, lưu ảnh làm bằng chứng.

Mô hình huấn luyện trong D:/model_training (xem nb1_bienso_yolo.ipynb, nb4_bienso_crnn.ipynb), xuất ra pc_server/models/.
"""
import hashlib
import hmac
import json
import re
import threading
import time
from contextlib import contextmanager
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from . import config

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".bmp"}

# ============================================================ định dạng biển số Việt Nam
# Biển ô tô:  51G-123.45 | 51G-1234 | 30LD-123.45     Biển xe máy: 59-X1 234.56 | 29-AB 123.45
# Dạng chuẩn hóa (không dấu): 2 số tỉnh + sê-ri (1–2 chữ, hoặc chữ + số) + 4–5 số.
PLATE_RE = re.compile(r"^(\d{2})([A-Z]{1,2}|[A-Z]\d)(\d{4,5})$")
TO_DIGIT = {"O": "0", "D": "0", "Q": "0", "U": "0", "I": "1", "L": "1", "J": "1", "Z": "2", "B": "8",
            "S": "5", "G": "6", "T": "7", "A": "4"}
TO_LETTER = {"0": "D", "8": "B", "5": "S", "6": "G", "2": "Z", "1": "T", "4": "A", "7": "T"}


def clean(text):
    return re.sub(r"[^0-9A-Z]", "", (text or "").upper())


def fix_plate(text):
    """Sửa nhầm lẫn chữ/số theo vị trí (2 ký tự đầu là số, ký tự thứ 3 là chữ, cuối là số)."""
    t = list(clean(text))
    if len(t) < 7:
        return "".join(t)
    for i in (0, 1):
        t[i] = TO_DIGIT.get(t[i], t[i])
    t[2] = TO_LETTER.get(t[2], t[2])
    # 4 ký tự cuối luôn là số; biển 9 ký tự (sê-ri 2 ký tự + 5 số) thì ký tự thứ 5 cũng là số.
    # Ký tự thứ 4 của biển 8 ký tự còn mơ hồ (51G-123.45 hay 30LD-1234) nên giữ nguyên.
    tail = 5 if len(t) == 9 else 4
    for i in range(max(3, len(t) - tail), len(t)):
        t[i] = TO_DIGIT.get(t[i], t[i])
    return "".join(t)


def is_valid(plate):
    return bool(PLATE_RE.match(plate or ""))


def pretty(plate):
    """51G12345 -> 51G-123.45 ; 59X123456 -> 59-X1 234.56 ; 51G1234 -> 51G-1234."""
    m = PLATE_RE.match(plate or "")
    if not m:
        return plate or ""
    prov, series, num = m.groups()
    num_s = f"{num[:3]}.{num[3:]}" if len(num) == 5 else num
    if len(series) == 2 and series[1].isdigit():  # sê-ri xe máy (X1, B2...)
        return f"{prov}-{series} {num_s}"
    return f"{prov}{series}-{num_s}"


def distance(a, b):
    """Khoảng cách Levenshtein (để so khớp biển lúc ra với lúc vào khi OCR sai 1 ký tự)."""
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


# ============================================================ cấu hình camera biển số
CAM_PATH = config.DATA_DIR / "plate_cam.json"
DEFAULT_CAM = {
    "url": config.PLATE_CAM_URL,   # http://<ip-esp32>  | thư mục/ảnh để chạy thử | "" = tắt
    "key": config.PLATE_CAM_KEY,   # khóa truy cập ESP32-CAM (?key=...), khớp CAM_KEY trong firmware
    # vùng ảnh (tỉ lệ 0–1: x1, y1, x2, y2) của từng làn. Mặc định cả khung hình: camera đặt ngay chỗ cần quét.
    # Một camera nhìn cả hai làn thì chia đôi, vd. in [0, 0, 0.5, 1] và out [0.5, 0, 1, 1].
    "roi": {"in": [0.0, 0.0, 1.0, 1.0], "out": [0.0, 0.0, 1.0, 1.0]},
    "flash": 80,                   # đèn flash ESP32-CAM bật khi chụp biển (0 = tắt, 1–255; lóa biển thì giảm)
}


def load_cam():
    cfg = json.loads(json.dumps(DEFAULT_CAM))
    try:
        saved = json.loads(CAM_PATH.read_text(encoding="utf-8"))
        cfg.update({k: v for k, v in saved.items() if k in cfg})
    except (OSError, ValueError):
        pass
    return cfg


def save_cam(cfg):
    CAM_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


# ============================================================ ngưỡng AI biển số (chỉnh trên trang Thiết bị & AI)
AI_PATH = config.DATA_DIR / "plate_ai.json"
AI_DEFAULT = {"det_conf": config.PLATE_DET_CONF,   # bước 1: YOLO chỉ nhận khung biển có độ tin cậy >= ngưỡng này
              "min_conf": config.PLATE_MIN_CONF}   # bước 2: kết quả đọc (sau bỏ phiếu) >= ngưỡng này mới chấp nhận


def load_ai():
    cfg = dict(AI_DEFAULT)
    try:
        saved = json.loads(AI_PATH.read_text(encoding="utf-8"))
        cfg.update({k: float(v) for k, v in saved.items() if k in cfg})
    except (OSError, ValueError, TypeError):
        pass
    return cfg


AI = load_ai()  # dùng chung, set_ai() đổi tại chỗ nên có hiệu lực ngay ở lượt đọc kế tiếp


def set_ai(cfg):
    AI.update(cfg)
    AI_PATH.write_text(json.dumps(AI, indent=2), encoding="utf-8")


# ============================================================ nguồn ảnh
class CamAuthError(RuntimeError):
    """ESP32 từ chối lệnh, hoặc câu trả lời không mang chữ ký hợp lệ (camera giả / bị chèn giữa đường)."""


_HEX32 = re.compile(r"^[0-9a-f]{32}$")


class CamStream:
    """Luồng MJPEG :81/stream của ESP32-CAM, CHỈ mở khi có nơi cần: đang quét biển ở cổng ("scan") hoặc trang
    thu phí đang xem ("view"). Không còn ai cần thì giữ thêm LINGER_S giây rồi đóng -> ESP32 thôi phát, mát hơn.
    Đọc ở luồng nền, chỉ giữ khung JPEG mới nhất (nhận diện chậm hơn luồng cũng không bị trễ dần)."""

    PORT = 81
    LINGER_S = 4.0

    def __init__(self, cam):
        self.cam = cam
        self.cv = threading.Condition()
        self.users = defaultdict(int)
        self.jpeg, self.seq, self.t = None, 0, 0.0
        self.fps = 0.0
        self.error = ""
        self._thread = None
        self._idle_since = None
        self._reopen = False

    @property
    def active(self):
        return self._thread is not None and time.time() - self.t < 3

    def hold(self, tag):
        with self.cv:
            self.users[tag] += 1
            self._idle_since = None
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True, name="esp32-stream")
                self._thread.start()

    def drop(self, tag):
        with self.cv:
            self.users[tag] -= 1
            if self.users[tag] <= 0:
                del self.users[tag]
            self.cv.notify_all()

    @contextmanager
    def use(self, tag):
        self.hold(tag)
        try:
            yield self
        finally:
            self.drop(tag)

    def restart(self):
        """Đổi địa chỉ / khóa camera: lần đọc kế tiếp mở lại luồng với cấu hình mới."""
        with self.cv:
            self.seq += 1000          # khung cũ (camera cũ) coi như đã xem
            self.jpeg = None
            self._reopen = True

    def _wanted(self):
        """Gọi khi đang giữ self.cv."""
        if self.users:
            self._idle_since = None
            return True
        if self._idle_since is None:
            self._idle_since = time.time()
        return time.time() - self._idle_since < self.LINGER_S

    def wait_frame(self, after, timeout):
        """(seq, jpeg) của khung mới hơn `after`; hết giờ trả (after, None)."""
        end = time.time() + timeout
        with self.cv:
            while self.seq <= after or self.jpeg is None:
                left = end - time.time()
                if left <= 0:
                    return after, None
                self.cv.wait(min(left, 0.25))
            return self.seq, self.jpeg

    def _run(self):
        while True:
            with self.cv:
                if not self._wanted():
                    self._thread = None
                    self.jpeg = None
                    self.cv.notify_all()
                    return
            try:
                self._read()
            except Exception as e:
                self.error = f"{e}"
                with self.cv:
                    self.cv.notify_all()
                time.sleep(1.0)

    def _read(self):
        self._reopen = False
        url = self.cam.signed_url("/stream", {"_": str(int(time.time() * 1000))}, port=self.PORT)
        with urllib.request.urlopen(url, timeout=5) as r:
            last, self.fps = None, 0.0
            while True:
                with self.cv:
                    if not self._wanted() or self._reopen:
                        return            # đóng kết nối -> ESP32 dừng phát
                length = None
                while True:
                    line = r.readline()
                    if not line:
                        raise RuntimeError("ESP32 ngắt luồng")
                    line = line.strip()
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                    elif not line and length is not None:
                        break
                data = r.read(length)
                now = time.time()
                if last is not None:      # khung/s trung bình trượt (bỏ khung đầu: đến ngay khi mở luồng)
                    f = 1 / max(1e-3, now - last)
                    self.fps = 0.8 * self.fps + 0.2 * f if self.fps else f
                last = now
                with self.cv:
                    self.jpeg, self.seq, self.t, self.error = data, self.seq + 1, now, ""
                    self.cv.notify_all()
                self.cam.last_ok = now


class PlateCamera:
    """Lấy ảnh từ ESP32-CAM: luồng MJPEG mở theo yêu cầu (CamStream), hoặc từng ảnh qua /capture.

    Bảo mật (khớp esp32_cam.ino): mọi lệnh ký HMAC-SHA256(CAM_KEY, "req|<đường dẫn>?<tham số>&n=<nonce>"),
    nonce lấy từ /nonce hoặc header X-Nonce của câu trả lời trước, mỗi nonce dùng một lần. Câu trả lời phải mang
    X-Sig = HMAC(CAM_KEY, "resp|<nonce>|<nonce mới>|<sha256 nội dung>") — sai là bỏ (có thể là camera giả).
    CAM_KEY không bao giờ nằm trên URL. PLATE_CAM_LEGACY=1: tạm dùng kiểu cũ ?key= cho firmware chưa nạp lại."""

    NONCE_REUSE_S = 10   # ESP32 giữ nonce 15 s; dùng nonce nhận kèm câu trả lời trước nếu còn trong 10 s

    def __init__(self):
        self.cfg = load_cam()
        self.lock = threading.Lock()
        self._auth_lock = threading.RLock()
        self._next = None    # (nonce, thời điểm) nhận kèm câu trả lời trước
        self.last_ok = 0.0
        self.error = ""
        self.last_frame = None
        self._files, self._fi = [], 0
        self.stream = CamStream(self)
        self._seen = 0                 # số thứ tự khung luồng đã dùng gần nhất

    def configure(self, cfg):
        self.cfg = cfg
        self.error = ""
        self._files = []
        self._next = None
        self.stream.restart()

    def is_esp(self):
        """Nguồn ảnh là ESP32-CAM chạy firmware esp32_cam.ino (có luồng :81/stream, lệnh ký HMAC)."""
        base = (self.cfg.get("url") or "").strip().rstrip("/")
        return base.startswith("http") and not (base.endswith((".jpg", ".jpeg")) or "/capture" in base)

    # ------------------------------------------------ gọi ESP32 có ký HMAC
    def _base(self, port=None):
        u = urllib.parse.urlparse((self.cfg.get("url") or "").strip())
        host = u.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        p = port or u.port
        return f"{u.scheme}://{host}{f':{p}' if p else ''}"

    def _key(self):
        return str(self.cfg.get("key") or "")

    @staticmethod
    def _mac(key, msg):
        return hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()

    def _nonce(self, timeout):
        n = self._next
        self._next = None
        if n and time.time() - n[1] < self.NONCE_REUSE_S:
            return n[0]
        try:
            with urllib.request.urlopen(f"{self._base()}/nonce", timeout=timeout) as r:
                v = json.loads(r.read().decode() or "{}").get("nonce", "")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise CamAuthError("ESP32 đang chạy firmware cũ (chưa có ký HMAC) — nạp lại esp32_cam.ino, "
                                   "hoặc tạm chạy server với PLATE_CAM_LEGACY=1") from None
            raise
        if not _HEX32.match(v):
            raise CamAuthError("ESP32 trả nonce không hợp lệ")
        return v

    def _signed_query(self, path, params, nonce):
        q = urllib.parse.urlencode([*params, ("n", nonce)])
        return f"{q}&sig={self._mac(self._key(), f'req|{path}?{q}')}"

    def signed_url(self, path, params=None, port=None, timeout=2.0):
        """URL đã ký cho lệnh không kiểm được chữ ký trả về (luồng MJPEG :81/stream)."""
        params = list((params or {}).items())
        key = self._key()
        if not key:
            q = urllib.parse.urlencode(params)
        elif config.PLATE_CAM_LEGACY:
            q = urllib.parse.urlencode([*params, ("key", key)])
        else:
            with self._auth_lock:
                q = self._signed_query(path, params, self._nonce(timeout))
        return f"{self._base(port)}{path}?{q}"

    def request(self, path, params=None, timeout=2.0):
        """Gọi một lệnh của ESP32 (/capture, /control, /status), trả về nội dung đã kiểm chữ ký."""
        params = list((params or {}).items())
        key = self._key()
        if not key or config.PLATE_CAM_LEGACY:
            q = urllib.parse.urlencode([*params, *([("key", key)] if key else [])])
            with urllib.request.urlopen(f"{self._base()}{path}?{q}", timeout=timeout) as r:
                return r.read()
        with self._auth_lock:
            for attempt in (0, 1):
                nonce = self._nonce(timeout)
                url = f"{self._base()}{path}?{self._signed_query(path, params, nonce)}"
                try:
                    with urllib.request.urlopen(url, timeout=timeout) as r:
                        body, nxt, rsig = r.read(), r.headers.get("X-Nonce", ""), r.headers.get("X-Sig", "")
                except urllib.error.HTTPError as e:
                    why = e.read().decode(errors="replace")[:80]
                    if e.code == 401 and "nonce" in why and attempt == 0:
                        continue      # nonce vừa hết hạn / bị thay -> lấy nonce mới, thử lại một lần
                    raise CamAuthError(f"ESP32 từ chối lệnh {path}: {why or e.code} (kiểm tra CAM_KEY)") from None
                want = self._mac(key, f"resp|{nonce}|{nxt}|{hashlib.sha256(body).hexdigest()}")
                if not hmac.compare_digest(want, rsig):
                    raise CamAuthError(f"Câu trả lời {path} không có chữ ký hợp lệ — có thể là camera giả "
                                       "hoặc bị chèn giữa đường, đã bỏ")
                if _HEX32.match(nxt):
                    self._next = (nxt, time.time())
                return body

    def online(self):
        return time.time() - self.last_ok < 30

    def grab(self, timeout=1.5):
        url = (self.cfg.get("url") or "").strip()
        if not url:
            self.error = "chưa cấu hình camera biển số"
            return None
        try:
            with self.lock:
                img = self._grab_file(url) if not url.startswith("http") else self._grab_http(url, timeout)
            if img is None:
                raise RuntimeError("ảnh rỗng / không giải mã được")
            self.last_ok, self.error, self.last_frame = time.time(), "", img
            return img
        except Exception as e:
            self.error = f"{e}"
            return None

    def grab_live(self, timeout=1.5):
        """Khung MỚI (chưa dùng) từ luồng stream của ESP32. Luồng không chạy được -> chụp /capture thay.
        Gọi trong `with cam.stream.use(...)` để luồng không bị đóng giữa chừng."""
        if not self.is_esp():
            return self.grab(timeout)
        seq, jpg = self.stream.wait_frame(self._seen, timeout)
        if jpg is None:
            if self.stream.error:          # cổng 81 tắt / lỗi -> vẫn đọc được biển bằng ảnh chụp
                return self.grab(timeout)
            self.error = "luồng ESP32-CAM chưa có khung mới"
            return None
        self._seen = seq
        img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None
        self.last_ok, self.error, self.last_frame = time.time(), "", img
        return img

    def _grab_http(self, url, timeout):
        base = url.rstrip("/")
        if base.endswith((".jpg", ".jpeg")) or "/capture" in base:   # nguồn ảnh khác (không phải firmware này)
            q = urllib.parse.urlencode({"_": str(int(time.time() * 1000))})
            with urllib.request.urlopen(f"{base}{'&' if '?' in base else '?'}{q}", timeout=timeout) as r:
                data = r.read()
        else:
            data = self.request("/capture", {"_": str(int(time.time() * 1000))}, timeout=timeout)
        return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)

    def set_flash(self, level):
        """Bật/tắt đèn flash GPIO4 của ESP32-CAM (/control?flash=0..255). Lỗi thì bỏ qua — chỉ là hỗ trợ ánh sáng."""
        url = (self.cfg.get("url") or "").strip()
        if not url.startswith("http"):
            return False
        try:
            self.request("/control", {"flash": int(max(0, min(255, level)))}, timeout=1.0)
            return True
        except Exception:
            return False

    def _grab_file(self, path):
        """Chạy thử không cần ESP32: một ảnh, hoặc thư mục ảnh (lần lượt từng ảnh mỗi lần xe tới)."""
        p = Path(path)
        if p.is_dir():
            if not self._files:
                self._files = sorted(f for f in p.iterdir() if f.suffix.lower() in IMAGE_EXT)
            if not self._files:
                raise RuntimeError("thư mục không có ảnh")
            f = self._files[self._fi % len(self._files)]
            return cv2.imread(str(f))
        if not p.exists():
            raise RuntimeError(f"không thấy {path}")
        return cv2.imread(str(p))

    def next_file(self):
        """Sang ảnh tiếp theo (chế độ thư mục) sau mỗi lượt đọc."""
        self._fi += 1


# ============================================================ mô hình
def _crop_roi(img, roi):
    h, w = img.shape[:2]
    x1, y1, x2, y2 = roi or (0, 0, 1, 1)
    a, b = int(max(0, min(x1, x2)) * w), int(max(0, min(y1, y2)) * h)
    c, d = int(min(1, max(x1, x2)) * w), int(min(1, max(y1, y2)) * h)
    if c - a < 16 or d - b < 16:
        return img, (0, 0)
    return img[b:d, a:c], (a, b)


def ocr_input(crop, meta, two_rows=None):
    """Tiền xử lý ảnh biển cho OCR — GIỐNG HỆT hàm cùng tên trong model_training/plate_lib.py.

    Biển 2 dòng: cắt đôi theo chiều cao rồi ghép ngang thành 1 dòng, nhờ vậy một mô hình CRNN đọc được
    cả biển dài lẫn biển vuông. two_rows lấy từ lớp YOLO (plate_1row / plate_2row); None = đoán theo tỉ lệ.
    """
    H, W = meta["img_h"], meta["img_w"]
    g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    h, w = g.shape[:2]
    if two_rows is None:
        two_rows = w / max(h, 1) < meta.get("split_ratio", 2.2)
    if two_rows:
        ov = int(h * 0.04)
        top, bot = g[: h // 2 + ov], g[h // 2 - ov:]
        g = np.hstack([cv2.resize(top, (W // 2, H)), cv2.resize(bot, (W // 2, H))])
    else:
        g = cv2.resize(g, (W, H))
    x = g.astype(np.float32) / 255.0
    return (x - meta.get("mean", 0.5)) / meta.get("std", 0.5)


class PlateModel:
    """YOLO phát hiện biển + CRNN-CTC đọc ký tự. Thiếu mô hình thì báo lỗi rõ ràng, không làm hỏng server."""

    def __init__(self):
        self.det = self.ocr = self.meta = None
        self.error = ""
        self.lock = threading.Lock()
        try:
            import torch
            self.torch = torch
            if not config.PLATE_DET_MODEL.exists():
                raise FileNotFoundError(f"chưa có {config.PLATE_DET_MODEL.name} (huấn luyện trong model_training)")
            if not config.PLATE_OCR_MODEL.exists():
                raise FileNotFoundError(f"chưa có {config.PLATE_OCR_MODEL.name} (huấn luyện trong model_training)")
            from ultralytics import YOLO
            self.det = YOLO(str(config.PLATE_DET_MODEL))
            self.meta = json.loads(config.PLATE_OCR_MODEL.with_suffix(".json").read_text(encoding="utf-8"))
            self.ocr = torch.jit.load(str(config.PLATE_OCR_MODEL), map_location="cpu").eval()
            self.alphabet = self.meta["alphabet"]  # chỉ số 0 = blank của CTC
        except Exception as e:
            self.error = f"Mô hình biển số: {e}"
            print("[plate]", self.error)
            return
        # chạy nháp 1 lần: lần suy luận đầu chậm (~2 s: khởi tạo YOLO/torch), không để xe đầu tiên phải chờ
        try:
            t = time.time()
            self.recognize(np.zeros((480, 640, 3), np.uint8))
            print(f"[plate] mô hình sẵn sàng (khởi động nóng {time.time() - t:.1f}s)")
        except Exception as e:
            print("[plate] khởi động nóng lỗi (bỏ qua):", e)

    @property
    def ready(self):
        return self.det is not None and self.ocr is not None

    def detect(self, img):
        r = self.det.predict(img, conf=AI["det_conf"], imgsz=config.PLATE_DET_IMGSZ, verbose=False)[0]
        names = r.names or {}
        out = []
        for b in r.boxes:
            x1, y1, x2, y2 = b.xyxy[0].tolist()
            name = str(names.get(int(b.cls[0]), ""))
            two = True if "2" in name else False if "1" in name else None  # mô hình 1 lớp -> đoán theo tỉ lệ
            out.append(([x1, y1, x2, y2], float(b.conf[0]), two))
        return out

    def read(self, crops, rows=None):
        if not crops:
            return []
        rows = rows or [None] * len(crops)
        x = np.stack([ocr_input(c, self.meta, r) for c, r in zip(crops, rows)])[:, None]
        with self.torch.no_grad():
            logits = self.ocr(self.torch.from_numpy(x))           # (N, T, C)
            prob = logits.softmax(-1).numpy()
        res = []
        for p in prob:
            idx, conf = p.argmax(-1), p.max(-1)
            chars, confs, prev = [], [], 0
            for i, c in zip(idx, conf):
                if i != prev and i != 0:
                    chars.append(self.alphabet[i - 1])
                    confs.append(c)
                prev = i
            res.append(("".join(chars), float(np.min(confs)) if confs else 0.0))
        return res

    def recognize(self, img):
        """Trả về [(biển_chuẩn_hóa, độ_tin_cậy, box)] theo thứ tự box lớn (xe gần) trước."""
        with self.lock:
            boxes = self.detect(img)
            h, w = img.shape[:2]
            crops = []
            for (x1, y1, x2, y2), _, _ in boxes:
                px, py = (x2 - x1) * 0.06, (y2 - y1) * 0.10
                a, b = int(max(0, x1 - px)), int(max(0, y1 - py))
                c, d = int(min(w, x2 + px)), int(min(h, y2 + py))
                crops.append(img[b:d, a:c])
            texts = self.read(crops, [b[2] for b in boxes])
        out = []
        for ((box, dconf, _), (text, oconf)) in zip(boxes, texts):
            plate = fix_plate(text)
            out.append((plate, dconf * oconf, box))
        out.sort(key=lambda r: -(r[2][2] - r[2][0]) * (r[2][3] - r[2][1]))
        return out


# ============================================================ xếp lượt dùng camera (1 camera cho 2 cổng)
class CameraQueue:
    """Mỗi lúc chỉ một cổng dùng camera (1 camera cho 2 cổng). Hai cổng cùng chờ thì cổng RA được phục vụ trước.
    Một lượt đang đọc dở thì không bị ngắt."""

    PRIORITY = ("out", "in")

    def __init__(self):
        self.cv = threading.Condition()
        self.owner = None
        self.waiting = {}

    def _turn(self, gate):
        if self.owner is not None:
            return False
        for g in self.PRIORITY:
            if g == gate:
                break
            if g in self.waiting:
                return False
        return True

    def acquire(self, gate, timeout, cancel=None):
        t0 = time.time()
        with self.cv:
            self.waiting[gate] = t0
            try:
                while not self._turn(gate):
                    left = timeout - (time.time() - t0)
                    if left <= 0 or (cancel is not None and cancel.is_set()):
                        return False
                    self.cv.wait(min(0.05, left))
                self.owner = gate
                return True
            finally:
                self.waiting.pop(gate, None)

    def release(self, gate):
        with self.cv:
            if self.owner == gate:
                self.owner = None
            self.cv.notify_all()


# ============================================================ đọc biển số tại cổng
class PlateReader:
    def __init__(self):
        self.cam = PlateCamera()
        self.model = None
        self.recent = []  # vài lần đọc gần nhất (hiện trên trang Thiết bị)
        self._load_lock = threading.Lock()
        self.queue = CameraQueue()
        self._cancel = {"in": threading.Event(), "out": threading.Event()}   # Pi báo xe đã rời cổng -> dừng quét
        self.scanning = {}   # cổng -> thời điểm bắt đầu quét (có xe đang chờ ở cổng); trang thu phí hiện thông báo
        self.on_change = None   # main.py gán: đẩy trạng thái mới lên dashboard khi bắt đầu / xong một lượt quét

    def cancel(self, gate):
        """Pi báo cảm biến không còn thấy xe ở cổng `gate`: dừng lượt quét đang chạy (hoặc đang chờ camera)."""
        if gate in self._cancel:
            self._cancel[gate].set()

    def ensure_model(self):
        with self._load_lock:
            if self.model is None:
                self.model = PlateModel()
            return self.model

    def reload_model(self):
        with self._load_lock:
            self.model = None
        return self.ensure_model()

    @property
    def enabled(self):
        return bool((self.cam.cfg.get("url") or "").strip())

    def status(self):
        m = self.model
        st = self.cam.stream
        return {"enabled": self.enabled, "url": self.cam.cfg.get("url"), "online": self.cam.online(),
                "error": self.cam.error, "model_ready": bool(m and m.ready),
                "scanning": dict(self.scanning), "live": self.cam.is_esp(),
                "stream": {"active": st.active, "fps": round(st.fps, 1) if st.active else 0, "error": st.error},
                "model_error": m.error if m else "", "roi": self.cam.cfg.get("roi"),
                "required": config.PLATE_REQUIRED, "recent": self.recent[:8]}

    @staticmethod
    def model_info():
        """Mô tả 2 mô hình biển số (đọc từ file .json đi kèm, không cần nạp mô hình) cho trang Thiết bị."""
        meta_f = config.PLATE_OCR_MODEL.with_suffix(".json")
        try:
            meta = json.loads(meta_f.read_text(encoding="utf-8")) if meta_f.exists() else {}
        except Exception:
            meta = {}
        return {"det_file": config.PLATE_DET_MODEL.name, "det_exists": config.PLATE_DET_MODEL.exists(),
                "ocr_file": config.PLATE_OCR_MODEL.name, "ocr_exists": config.PLATE_OCR_MODEL.exists(),
                "det_arch": meta.get("det_arch"), "ocr_arch": meta.get("arch"),
                "det_metrics": meta.get("det_metrics") or {}, "ocr_metrics": meta.get("ocr_metrics") or {},
                "e2e_metrics": meta.get("e2e_metrics") or {}, "datasets": meta.get("datasets") or [],
                "created": meta.get("created")}

    FLASH_WARMUP_S = 0.25  # chờ cảm biến ảnh chỉnh lại độ phơi sáng sau khi bật flash

    def _changed(self):
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass

    def read(self, gate, budget=None):
        """Đọc biển số ở một cổng: mở luồng stream ESP32-CAM (camera đặt sẵn ở chỗ quét), bật flash rồi QUÉT
        LIÊN TỤC (nhận diện từng khung mới) tới khi chốt được biển (PLATE_CONFIRM khung đọc ra cùng một biển hợp
        lệ), Pi báo xe đã rời cổng (cancel), hoặc hết `budget` giây (gồm chờ lượt camera + quét). Xong thì đóng
        luồng, tắt flash.

        Trả về dict: plate (chuẩn hóa hoặc None), display, conf, image (ảnh bằng chứng), reason, cancelled,
        timing {wait_ms, frames, capture_ms, detect_ms, read_ms} để biết chậm ở bước nào.
        """
        self.scanning[gate] = time.time()
        self._changed()
        try:
            return self._read(gate, budget)
        finally:
            self.scanning.pop(gate, None)
            self._changed()

    def _read(self, gate, budget):
        t0 = time.time()
        cancel = self._cancel.get(gate) or threading.Event()
        cancel.clear()
        budget = budget or config.PLATE_BUDGET
        t = {"wait_ms": 0, "frames": 0, "capture_ms": 0, "detect_ms": 0, "flash": False}
        if not self.queue.acquire(gate, timeout=max(0.5, budget - 1.0), cancel=cancel):
            if cancel.is_set():
                res = self._cancelled(gate)
            else:
                res = self._done(gate, None, 0.0, None, "Camera đang bận với cổng kia quá lâu")
            res["timing"] = {**t, "wait_ms": int((time.time() - t0) * 1000), "read_ms": int((time.time() - t0) * 1000)}
            return res
        try:
            t["wait_ms"] = int((time.time() - t0) * 1000)
            self._t = t
            if self.cam.is_esp():
                self.cam.stream.hold("scan")     # mở luồng ngay, song song với bật flash
            flash = int(self.cam.cfg.get("flash") or 0)
            if flash > 0 and self.enabled and not cancel.is_set():
                t["flash"] = self.cam.set_flash(flash)
                if t["flash"]:
                    time.sleep(self.FLASH_WARMUP_S)
            try:
                res = self._scan(gate, budget, t0, cancel)
            finally:
                if t["flash"]:
                    self.cam.set_flash(0)
                if self.cam.is_esp():
                    self.cam.stream.drop("scan")
            res["timing"] = {**t, "read_ms": int((time.time() - t0) * 1000)}
            return res
        finally:
            self.queue.release(gate)

    def _cancelled(self, gate):
        r = self._done(gate, None, 0.0, None, "Xe đã rời cổng trước khi đọc được biển — dừng quét")
        r["cancelled"] = True
        return r

    def _scan(self, gate, budget, t0, cancel):
        model = self.ensure_model()
        if not self.enabled:
            return self._done(gate, None, 0.0, None, "Chưa cấu hình camera biển số")
        if not model.ready:
            return self._done(gate, None, 0.0, None, model.error)
        roi = (self.cam.cfg.get("roi") or {}).get(gate)
        votes = defaultdict(float)      # tổng điểm mỗi biển (kể cả đọc chưa chắc) -> đoán khi hết giờ
        hits = defaultdict(int)         # số ảnh đọc ra biển HỢP LỆ, đủ tin cậy
        conf_sum = defaultdict(float)
        best_img, best_score, per_frame = None, -1.0, []
        frames, winner, cancelled = 0, None, False
        while True:
            if cancel.is_set():
                cancelled = True
                break
            left = budget - (time.time() - t0)
            if left <= 0:
                break
            tc = time.time()
            img = self.cam.grab_live(timeout=max(0.3, min(2.0, left)))
            self._t["capture_ms"] += int((time.time() - tc) * 1000)
            if img is None:              # ESP32 lỡ một ảnh: thử lại, không bỏ cả lượt
                time.sleep(0.2)
                continue
            frames += 1
            td = time.time()
            view, (ox, oy) = _crop_roi(img, roi)
            reads = model.recognize(view)
            self._t["detect_ms"] += int((time.time() - td) * 1000)
            if not reads:
                per_frame.append(None)
                if best_img is None:
                    best_img = img
            else:
                plate, conf, box = reads[0]  # biển lớn nhất trong làn = xe đang ở cổng
                per_frame.append(f"{plate or '?'}:{conf:.2f}")
                valid = bool(plate) and is_valid(plate)
                score = conf * (1.0 if valid else 0.3)
                votes[plate] += score
                if score > best_score:
                    best_score = score
                    best_img = self._annotate(img, [box[0] + ox, box[1] + oy, box[2] + ox, box[3] + oy], plate)
                if valid and conf >= AI["min_conf"]:
                    hits[plate] += 1
                    conf_sum[plate] += conf
                    if hits[plate] >= config.PLATE_CONFIRM:
                        winner = plate
                        break
            if config.PLATE_FRAME_GAP_S > 0:
                time.sleep(config.PLATE_FRAME_GAP_S)
        self._t["frames"] = frames
        self._t["per_frame"] = per_frame[-12:]   # vd ["51G12345:0.91", None, "51G12345:0.88"] — xem ảnh nào hỏng
        if self.cam.cfg.get("url") and not str(self.cam.cfg["url"]).startswith("http"):
            self.cam.next_file()
        if cancelled and winner is None:
            return self._cancelled(gate)
        if frames == 0:
            return self._done(gate, None, 0.0, None, f"Không lấy được ảnh: {self.cam.error}")
        image = self._save(gate, best_img)
        if winner is None and hits:      # hết giờ: lấy biển đọc chắc chắn nhiều lần nhất (dù chưa đủ PLATE_CONFIRM)
            winner = max(hits, key=lambda p: (hits[p], conf_sum[p]))
        if winner:
            return self._done(gate, winner, conf_sum[winner] / hits[winner], image, "")
        if not votes:
            return self._done(gate, None, 0.0, image, f"Không thấy biển số sau {frames} ảnh")
        guess = max(votes, key=votes.get)
        if not guess:
            return self._done(gate, None, 0.0, image, "Thấy biển nhưng không đọc được ký tự")
        return self._done(gate, None, min(1.0, votes[guess] / frames), image,
                          f"Đọc chưa chắc chắn sau {frames} ảnh ({pretty(guess)})", guess=guess)

    def _done(self, gate, plate, conf, image, reason, guess=None):
        r = {"gate": gate, "plate": plate, "display": pretty(plate) if plate else None, "conf": round(conf, 3),
             "image": image, "reason": reason, "guess": guess, "ts": time.time()}
        self.recent = [r, *self.recent][:20]
        return r

    @staticmethod
    def _annotate(img, box, plate):
        img = img.copy()
        x1, y1, x2, y2 = map(int, box)
        cv2.rectangle(img, (x1, y1), (x2, y2), (0, 220, 120), 2)
        cv2.putText(img, pretty(plate) or plate, (x1, max(18, y1 - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                    (0, 220, 120), 2, cv2.LINE_AA)
        return img

    @staticmethod
    def _save(gate, img):
        if img is None:
            return None
        day = datetime.now().strftime("%Y%m%d")
        folder = config.PLATE_IMG_DIR / day
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{datetime.now().strftime('%H%M%S_%f')[:-3]}_{gate}.jpg"
        cv2.imwrite(str(folder / name), img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        return f"{day}/{name}"
