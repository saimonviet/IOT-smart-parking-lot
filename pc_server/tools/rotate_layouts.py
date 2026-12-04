"""Xoay 180° sơ đồ bãi đang dùng (config/layout.json) và mọi mẫu sơ đồ (config/presets/*.json).

Chỉ xoay phần SƠ ĐỒ nhìn từ trên xuống (nút đường đi, khung ô trên sơ đồ, trang trí) — dùng cho web và màn TFT.
Vùng camera nhận diện từng ô (roi) và khung hình camera giữ nguyên. Hướng rẽ (trái/phải) chỉ đường vẫn đúng
vì xoay 180° không lật gương.

Chạy lại lần nữa = xoay về như cũ. Trước khi ghi, bản gốc được chép vào data/layout_backup_<thời gian>/.

    python tools/rotate_layouts.py            # xoay tất cả
    python tools/rotate_layouts.py --dry-run  # chỉ in sẽ xoay những file nào

Tắt server trước khi chạy (server giữ sơ đồ trong bộ nhớ), chạy xong thì bật lại `python run.py`.
"""
import argparse
import json
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"


def _is_pt(p):
    return isinstance(p, (list, tuple)) and len(p) == 2 and all(isinstance(v, (int, float)) for v in p)


def _rot_pts(v, W, H):
    """Xoay điểm / danh sách điểm (lồng nhau tùy ý) quanh tâm sơ đồ."""
    if _is_pt(v):
        return [W - v[0], H - v[1]]
    if isinstance(v, list):
        return [_rot_pts(x, W, H) for x in v]
    if isinstance(v, dict):
        return {k: _rot_pts(x, W, H) for k, x in v.items()}
    return v


def rotate180(L):
    frame = L.get("frame") or {"width": 640, "height": 480}
    if not L.get("map"):
        # sơ đồ cũ chưa có khung sơ đồ riêng: tạo từ vùng camera để xoay không đụng tới roi
        L["map"] = {"width": frame["width"], "height": frame["height"]}
    W, H = L["map"]["width"], L["map"]["height"]
    L["nodes"] = {k: [W - x, H - y] for k, (x, y) in L["nodes"].items()}
    for s in L["slots"]:
        m = s.get("map")
        if not m:
            xs, ys = [p[0] for p in s["roi"]], [p[1] for p in s["roi"]]
            m = {"x": min(xs), "y": min(ys), "w": max(xs) - min(xs), "h": max(ys) - min(ys), "rot": 0}
        # khung xoay quanh tâm của nó -> xoay 180° chỉ đổi vị trí tâm, góc xoay giữ nguyên
        s["map"] = {**m, "x": W - m["x"] - m["w"], "y": H - m["y"] - m["h"]}
    if L.get("decor"):
        L["decor"] = _rot_pts(L["decor"], W, H)
    return L


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    files = [CONFIG / "layout.json", *sorted((CONFIG / "presets").glob("*.json"))]
    files = [f for f in files if f.exists()]
    if args.dry_run:
        for f in files:
            print("sẽ xoay:", f.relative_to(ROOT))
        return
    backup = ROOT / "data" / f"layout_backup_{time.strftime('%Y%m%d-%H%M%S')}"
    backup.mkdir(parents=True)
    for f in files:
        shutil.copy2(f, backup / (f"preset_{f.name}" if f.parent.name == "presets" else f.name))
        doc = json.loads(f.read_text(encoding="utf-8"))
        if "layout" in doc:          # file mẫu: {"name", "builtin", "created", "layout"}
            doc["layout"] = rotate180(doc["layout"])
            name = doc.get("name")
        else:
            doc = rotate180(doc)
            name = "sơ đồ đang dùng"
        f.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"đã xoay 180°: {f.relative_to(ROOT)}  ({name})")
    print(f"bản gốc lưu ở: {backup.relative_to(ROOT)}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
