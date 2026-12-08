"""Thu phí ở cổng ra: tài khoản nhận tiền + mã VietQR (chuẩn EMVCo / NAPAS 247) có sẵn số tiền và nội dung.

Mã QR được tạo ngay trên server (không gọi dịch vụ ngoài): khách mở app ngân hàng bất kỳ, quét là ra sẵn
người nhận, số tiền, nội dung chuyển khoản. Server KHÔNG tự biết tiền đã về tài khoản hay chưa (cần API/webhook
của ngân hàng) -> nhân viên xem thông báo nhận tiền rồi bấm xác nhận trên trang Thu phí.
"""
import io
import json
import re
import unicodedata

from . import config

# BIN (mã định danh ngân hàng NAPAS) của các ngân hàng phổ biến; ngân hàng khác nhập BIN tay
BANKS = [
    {"bin": "970436", "code": "VCB", "name": "Vietcombank"},
    {"bin": "970415", "code": "CTG", "name": "VietinBank"},
    {"bin": "970418", "code": "BIDV", "name": "BIDV"},
    {"bin": "970405", "code": "AGR", "name": "Agribank"},
    {"bin": "970422", "code": "MB", "name": "MB Bank"},
    {"bin": "970407", "code": "TCB", "name": "Techcombank"},
    {"bin": "970416", "code": "ACB", "name": "ACB"},
    {"bin": "970432", "code": "VPB", "name": "VPBank"},
    {"bin": "970423", "code": "TPB", "name": "TPBank"},
    {"bin": "970403", "code": "STB", "name": "Sacombank"},
    {"bin": "970441", "code": "VIB", "name": "VIB"},
    {"bin": "970437", "code": "HDB", "name": "HDBank"},
    {"bin": "970443", "code": "SHB", "name": "SHB"},
    {"bin": "970448", "code": "OCB", "name": "OCB"},
    {"bin": "970426", "code": "MSB", "name": "MSB"},
    {"bin": "970440", "code": "SEAB", "name": "SeABank"},
    {"bin": "970431", "code": "EIB", "name": "Eximbank"},
    {"bin": "970449", "code": "LPB", "name": "LPBank"},
]

DEFAULT = {"bank_bin": "", "account_no": "", "account_name": "", "memo_prefix": "GUIXE"}
PATH = config.DATA_DIR / "payment.json"
METHODS = {"transfer": "chuyển khoản", "cash": "tiền mặt"}


def load():
    try:
        return {**DEFAULT, **json.loads(PATH.read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return dict(DEFAULT)


def ascii_upper(text, keep=" "):
    """Bỏ dấu tiếng Việt, chỉ giữ A-Z 0-9 (+ ký tự trong keep) — app ngân hàng chỉ nhận nội dung không dấu."""
    t = unicodedata.normalize("NFD", text or "").replace("đ", "d").replace("Đ", "D")
    t = "".join(c for c in t if unicodedata.category(c) != "Mn").upper()
    return re.sub(rf"[^A-Z0-9{re.escape(keep)}]", "", t)


def validate(body):
    """Trả về cấu hình đã chuẩn hóa hoặc ném ValueError với lời nhắn tiếng Việt."""
    bin_ = str(body.get("bank_bin", "")).strip()
    acc = re.sub(r"\s", "", str(body.get("account_no", "")))
    name = " ".join(ascii_upper(body.get("account_name", "")).split())
    prefix = ascii_upper(body.get("memo_prefix", ""), keep="")[:10] or DEFAULT["memo_prefix"]
    if not re.fullmatch(r"\d{6}", bin_):
        raise ValueError("Mã BIN ngân hàng phải gồm 6 chữ số (chọn ngân hàng trong danh sách)")
    if not re.fullmatch(r"[0-9A-Za-z]{4,19}", acc):
        raise ValueError("Số tài khoản phải gồm 4–19 chữ số/chữ cái, không dấu cách")
    if len(name) > 50:
        raise ValueError("Tên chủ tài khoản tối đa 50 ký tự")
    return {"bank_bin": bin_, "account_no": acc, "account_name": name, "memo_prefix": prefix}


def save(cfg):
    PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def ready(cfg=None):
    cfg = cfg or load()
    return bool(cfg["bank_bin"] and cfg["account_no"])


def bank_name(bin_):
    return next((b["name"] for b in BANKS if b["bin"] == bin_), f"BIN {bin_}" if bin_ else "")


def memo(cfg, visit):
    """Nội dung chuyển khoản, vd. 'GUIXE 123 51G12345' — có mã lượt xe để nhân viên đối chiếu."""
    return f"{cfg['memo_prefix']} {visit['id']} {visit['plate']}"[:25]


# ------------------------------------------------------------------ VietQR (EMVCo Merchant-Presented QR)
def _tlv(tag, value):
    return f"{tag}{len(value):02d}{value}"


def _crc16(data: str) -> str:
    """CRC-16/CCITT-FALSE (đa thức 0x1021, khởi tạo 0xFFFF) — bắt buộc ở trường 63 của mã EMVCo."""
    crc = 0xFFFF
    for b in data.encode("utf-8"):
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return f"{crc:04X}"


def vietqr_payload(bank_bin, account_no, amount, note=""):
    beneficiary = _tlv("00", bank_bin) + _tlv("01", account_no)
    merchant = _tlv("00", "A000000727") + _tlv("01", beneficiary) + _tlv("02", "QRIBFTTA")  # NAPAS, CK tới tài khoản
    body = (_tlv("00", "01") + _tlv("01", "12")            # 12 = QR động (dùng một lần, có số tiền)
            + _tlv("38", merchant) + _tlv("53", "704")       # 704 = VND
            + (_tlv("54", str(int(amount))) if amount else "")
            + _tlv("58", "VN")
            + (_tlv("62", _tlv("08", note)) if note else ""))
    body += "6304"
    return body + _crc16(body)


def qr_rows(payload: str):
    """Ma trận điểm của mã QR: mỗi hàng một chuỗi '0'/'1' (1 = ô đen), không có viền.
    Gửi cho Raspberry Pi để vẽ thẳng lên màn TFT ở cổng ra — Pi không cần cài thư viện QR."""
    import segno
    q = segno.make(payload, error="l")   # mức sửa lỗi thấp -> ít ô hơn, mỗi ô to hơn trên màn nhỏ
    return ["".join("1" if v else "0" for v in row) for row in q.matrix_iter(scale=1, border=0)]


def qr_svg(payload: str) -> bytes:
    import segno  # pip install segno (thuần Python)
    buf = io.BytesIO()
    segno.make(payload, error="m").save(buf, kind="svg", scale=8, border=3, dark="#0b1220", light="#ffffff",
                                        xmldecl=False, svgns=True)
    return buf.getvalue()
