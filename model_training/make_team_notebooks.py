"""Sinh 4 notebook huấn luyện chia cho 4 thành viên (8 mô hình). Chạy: python make_team_notebooks.py

  nb1_bienso_yolo.ipynb              — phát hiện biển số: YOLO11n, YOLO11s, YOLO26n
  nb2_otrong_mobilenet.ipynb         — phân loại ô trống: MobileNetV3-Small, MobileNetV3-Large
  nb3_otrong_efficientnet_resnet.ipynb — phân loại ô trống: EfficientNet-B0, ResNet18
  nb4_bienso_crnn.ipynb              — đọc ký tự biển số: CRNN + CTC

mAlexNet (mô hình cơ sở của bài báo CNRPark) có F1 thấp nhất ở bước sàng lọc nên không đưa vào.
Mọi notebook dùng chung parking_lib.py / plate_lib.py, ghi kết quả vào results/team/<notebook>/,
KHÔNG tự ghi đè mô hình đang chạy trên server (đặt EXPORT_TO_SERVER=1 nếu muốn chép sang pc_server/models).
SMOKE=1: chạy thử toàn bộ trong vài phút với dữ liệu rất nhỏ (ghi vào results/_smoke/, kết quả không có ý nghĩa).
"""
import nbformat as nbf

KERNEL = {"kernelspec": {"name": "parking-train", "display_name": "Python (parking-train)", "language": "python"}}


class NB:
    def __init__(self):
        self.cells = []

    def md(self, s):
        self.cells.append(nbf.v4.new_markdown_cell(s.strip()))

    def code(self, s):
        self.cells.append(nbf.v4.new_code_cell(s.strip()))

    def save(self, name):
        nbf.write(nbf.v4.new_notebook(cells=self.cells, metadata=KERNEL), name)
        print("đã tạo", name, "với", len(self.cells), "ô")


# ============================================================ phần dùng chung
COMMON_PATHS = r'''
SMOKE = os.getenv("SMOKE") == "1"
ROOT = Path.cwd()
RES = ROOT / "results" / ("_smoke" if SMOKE else "team") / NB_NAME
RES.mkdir(parents=True, exist_ok=True)
SERVER_MODELS = Path(os.getenv("SERVER_MODELS", r"C:\Users\OS\OneDrive - The University of Technology\IOT_CKY\pc_server\models"))
EXPORT_TO_SERVER = os.getenv("EXPORT_TO_SERVER") == "1" and not SMOKE
'''


KAGGLE_SETUP = r"""
# Kaggle: dữ liệu nằm ở /kaggle/input (chỉ đọc), kết quả ghi vào /kaggle/working (tab Output).
# Cần: Accelerator = GPU, Internet = On, và Add Input các dataset của nhóm (xem README). Máy cá nhân: ô này không làm gì.
import os, sys, shutil, subprocess
from pathlib import Path

KAGGLE = Path("/kaggle/input").is_dir()

def kaggle_find(name):
    # file/thư mục `name` đầu tiên trong /kaggle/input (dataset có thể nằm ở /kaggle/input/<tên> hoặc sâu hơn)
    return next(Path("/kaggle/input").rglob(name), None) if KAGGLE else None

if KAGGLE:
    os.chdir("/kaggle/working")
    code = kaggle_find("parking_lib.py")
    assert code is not None, "Chưa Add Input dataset mã nguồn (iot-parking-code)"
    for f in list(code.parent.glob("*.py")) + list(code.parent.glob("*.pt")):
        shutil.copy(f, Path.cwd() / f.name)
    sys.path.insert(0, str(Path.cwd()))
    PIP
print("Kaggle:", KAGGLE, "| thư mục làm việc:", Path.cwd())
"""


# ============================================================ NB1: YOLO phát hiện biển số
def nb_yolo():
    nb = NB()
    nb.md(r"""
# Notebook 1 — Phát hiện biển số: so sánh 3 mô hình YOLO

**Người phụ trách:** xem Bảng phân công nhiệm vụ trong báo cáo.

| Mô hình | Ghi chú |
|---|---|
| **YOLO11n** | bản nano của YOLO11 |
| **YOLO11s** | bản small, nhiều tham số hơn ~3,6 lần |
| **YOLO26n** | bản nano thế hệ mới (mô hình đang dùng trên server) |

Cả ba được huấn luyện **cùng một quy trình** (cùng dữ liệu, số epoch, kích thước ảnh, tăng cường) rồi đánh giá trên **tập test**
(biển chưa từng thấy) để so sánh công bằng: Precision, Recall, mAP50, mAP50-95, thời gian CPU, số tham số và độ bền với ảnh
nhỏ/mờ/tối/nén mạnh kiểu ESP32-CAM. Mô hình được chọn: mAP50-95 cao nhất trong nhóm đủ nhanh; chênh < 0,01 coi như ngang nhau
thì lấy mô hình nhanh hơn.

Dữ liệu: `python prepare_plates.py` (VNLP + LP_detection, 2 lớp `plate_1row` / `plate_2row`).
Bị ngắt giữa chừng: chạy lại notebook sẽ train tiếp từ `last.pt` của mô hình đang dở.

**Trên Kaggle** (GPU T4, Internet On): Add Input 2 dataset `iot-parking-code` và `iot-parking-plates`.
Một phiên Kaggle tối đa 12 giờ: nếu không kịp cả 3 mô hình, sửa `MODELS` trong ô cấu hình để chạy từng phần.
""")
    nb.code(KAGGLE_SETUP.replace("PIP", 'subprocess.run([sys.executable, "-m", "pip", "install", "-q", "ultralytics==8.4.210"], check=True)'))
    nb.code(r'''
import json, time
import cv2, yaml
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import torch
import ultralytics
from ultralytics import YOLO

NB_NAME = "nb1_bienso_yolo"
''' + COMMON_PATHS + r'''
if KAGGLE:   # dataset chỉ đọc: viết lại plates.yaml trỏ tới thư mục ảnh trên Kaggle
    P = kaggle_find("plates.yaml").parent.parent
    DET_YAML = RES / "plates.yaml"
    DET_YAML.write_text(yaml.safe_dump({**yaml.safe_load((P / "det" / "plates.yaml").read_text()), "path": str(P / "det")}))
else:
    P = ROOT / "data" / "plates"
    DET_YAML = P / "det" / "plates.yaml"
assert DET_YAML.exists(), "Chưa có dữ liệu: chạy python prepare_plates.py"
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
MODELS = ["yolo11n.pt", "yolo11s.pt", "yolo26n.pt"]   # Kaggle hết giờ: chạy từng phần, vd. ["yolo11s.pt"]
CFG = dict(
    models=MODELS,
    epochs=1 if SMOKE else 40,
    fraction=0.05 if SMOKE else 1.0,
    imgsz=640, batch=32 if KAGGLE else 16,   # T4 16 GB: 32; GPU 4 GB: 16 (hết bộ nhớ thì giảm 8)
    patience=15, workers=min(6, os.cpu_count() or 2), seed=42,
    robust_images=30 if SMOKE else 400,
)
print("Thiết bị:", DEVICE, torch.cuda.get_device_name(0) if DEVICE == "cuda" else "", "| ultralytics", ultralytics.__version__,
      "| SMOKE" if SMOKE else "")
CFG
''')
    nb.md("## 1. Dữ liệu")
    nb.code(r'''
def det_stats(split):
    labs = list((P / "det" / "labels" / split).glob("*.txt"))
    c = {0: 0, 1: 0}
    for f in labs:
        for ln in f.read_text().split("\n"):
            if ln.strip(): c[int(ln.split()[0])] += 1
    return {"ảnh": len(labs), "biển 1 dòng": c[0], "biển 2 dòng": c[1]}
display(pd.DataFrame({s: det_stats(s) for s in ("train", "val", "test")}).T)
''')
    nb.md("## 2. Huấn luyện 3 mô hình (cùng quy trình)")
    nb.code(r'''
def run_dir(arch):
    return RES / "runs" / Path(arch).stem

def train_one(arch):
    d = run_dir(arch); last, best = d / "weights" / "last.pt", d / "weights" / "best.pt"
    done = (d / "results.csv").exists() and len(pd.read_csv(d / "results.csv")) >= CFG["epochs"]
    if best.exists() and done:
        print(arch, ": đã train xong, dùng lại", best); return best
    if last.exists() and not SMOKE:
        print(arch, ": train tiếp từ", last)
        try:
            YOLO(last).train(resume=True); return best
        except AssertionError as e:
            print("  không cần train tiếp:", e); return best
    t0 = time.time()
    YOLO(arch).train(data=str(DET_YAML), epochs=CFG["epochs"], imgsz=CFG["imgsz"], batch=CFG["batch"],
                     fraction=CFG["fraction"], patience=CFG["patience"], workers=CFG["workers"],
                     device=0 if DEVICE == "cuda" else "cpu", cos_lr=True, close_mosaic=10, degrees=5,
                     perspective=0.0005, fliplr=0.0,   # lật ngang làm ngược chữ -> tắt
                     hsv_v=0.5, scale=0.6, project=str(RES / "runs"), name=Path(arch).stem, exist_ok=True,
                     seed=CFG["seed"], plots=True, verbose=False)
    print(f"{arch}: train {(time.time() - t0) / 60:.1f} phút")
    return best

BEST = {}
for arch in CFG["models"]:
    BEST[Path(arch).stem] = train_one(arch)
BEST
''')
    nb.md("## 3. Đánh giá trên tập test")
    nb.code(r'''
def cpu_ms(weights, n=15):
    m = YOLO(weights); im = np.random.randint(0, 255, (768, 1024, 3), np.uint8)
    m.predict(im, imgsz=CFG["imgsz"], device="cpu", verbose=False)
    t = time.perf_counter()
    for _ in range(n): m.predict(im, imgsz=CFG["imgsz"], device="cpu", verbose=False)
    return (time.perf_counter() - t) / n * 1000

test_imgs = sorted((P / "det" / "images" / "test").glob("*"))[:CFG["robust_images"]]
def gt_boxes(p, w, h):
    out = []
    for ln in (P / "det" / "labels" / "test" / (p.stem + ".txt")).read_text().split("\n"):
        if ln.strip():
            c, cx, cy, bw, bh = map(float, ln.split())
            out.append([(cx - bw / 2) * w, (cy - bh / 2) * h, (cx + bw / 2) * w, (cy + bh / 2) * h])
    return out

def corrupt(im, kind):
    if kind == "gốc": return im
    if kind == "nhỏ (x0.4)": h, w = im.shape[:2]; return cv2.resize(cv2.resize(im, (int(w * .4), int(h * .4))), (w, h))
    if kind == "mờ": return cv2.GaussianBlur(im, (7, 7), 0)
    if kind == "tối": return (im * 0.35).astype(np.uint8)
    if kind == "JPEG q15": return cv2.imdecode(cv2.imencode(".jpg", im, [cv2.IMWRITE_JPEG_QUALITY, 15])[1], 1)

def robustness(weights):
    m, row = YOLO(weights), {}
    for kind in ["gốc", "nhỏ (x0.4)", "mờ", "tối", "JPEG q15"]:
        hit = tot = 0
        for p in test_imgs:
            im = corrupt(cv2.imread(str(p)), kind); h, w = im.shape[:2]
            r = m.predict(im, imgsz=CFG["imgsz"], conf=0.35, verbose=False)[0]
            boxes = r.boxes.xyxy.cpu().numpy() if len(r.boxes) else np.zeros((0, 4))
            for g in gt_boxes(p, w, h):
                tot += 1
                if len(boxes):
                    ix = np.clip(np.minimum(boxes[:, 2], g[2]) - np.maximum(boxes[:, 0], g[0]), 0, None)
                    iy = np.clip(np.minimum(boxes[:, 3], g[3]) - np.maximum(boxes[:, 1], g[1]), 0, None)
                    inter = ix * iy
                    uni = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1]) + (g[2] - g[0]) * (g[3] - g[1]) - inter
                    hit += (inter / uni).max() >= 0.5
        row[kind] = hit / max(1, tot)
    return row

rows, rob = [], {}
for name, best in BEST.items():
    v = YOLO(best).val(data=str(DET_YAML), split="test", imgsz=CFG["imgsz"], batch=CFG["batch"],
                       project=str(RES / "test"), name=name, exist_ok=True, verbose=False)
    hist = pd.read_csv(run_dir(name) / "results.csv")
    rows.append({"mô hình": name, "tham số (triệu)": sum(p.numel() for p in YOLO(best).model.parameters()) / 1e6,
                 "epoch đã train": len(hist), "precision": float(v.box.mp), "recall": float(v.box.mr),
                 "mAP50": float(v.box.map50), "mAP50-95": float(v.box.map), "CPU (ms/ảnh 1024x768)": cpu_ms(best)})
    rob[name] = robustness(best)
cmp = pd.DataFrame(rows).set_index("mô hình")
rob_df = pd.DataFrame(rob).T
cmp.to_csv(RES / "so_sanh_yolo.csv"); rob_df.to_csv(RES / "do_ben_yolo.csv")
display(cmp.style.format(precision=4).highlight_max(subset=["mAP50", "mAP50-95"], color="#bbf7d0"))
display(rob_df.style.format("{:.4f}"))
''')
    nb.code(r'''
fig, ax = plt.subplots(1, 3, figsize=(17, 4))
for name in BEST:
    h = pd.read_csv(run_dir(name) / "results.csv"); h.columns = h.columns.str.strip()
    ax[0].plot(h["epoch"], h["val/box_loss"], label=name)
    ax[1].plot(h["epoch"], h["metrics/mAP50-95(B)"], label=name)
ax[0].set_title("Box loss (val)"); ax[1].set_title("mAP50-95 (val)")
for a in ax[:2]: a.set_xlabel("epoch"); a.legend()
for name, r in cmp.iterrows():
    ax[2].scatter(r["CPU (ms/ảnh 1024x768)"], r["mAP50-95"], s=40 + r["tham số (triệu)"] * 30)
    ax[2].annotate(name, (r["CPU (ms/ảnh 1024x768)"], r["mAP50-95"]), xytext=(6, 4), textcoords="offset points")
ax[2].set_xlabel("CPU (ms/ảnh)"); ax[2].set_ylabel("mAP50-95 (test)"); ax[2].set_title("Độ chính xác và tốc độ")
plt.tight_layout(); plt.savefig(RES / "so_sanh_yolo.png", dpi=110); plt.show()
''')
    nb.md("## 4. Chọn mô hình và xuất")
    nb.code(r'''
fast = cmp[cmp["CPU (ms/ảnh 1024x768)"] < 150]
pool = fast if len(fast) else cmp
near = pool[pool["mAP50-95"] >= pool["mAP50-95"].max() - 0.01]
CHOSEN = near.sort_values("CPU (ms/ảnh 1024x768)").index[0]
print("Mô hình được chọn:", CHOSEN)
shutil.copy(BEST[CHOSEN], RES / "plate_det.pt")
summary = {"chosen": CHOSEN, "comparison": cmp.reset_index().to_dict("records"),
           "robustness": rob_df.reset_index().to_dict("records"), "cfg": CFG, "smoke": SMOKE,
           "created": time.strftime("%Y-%m-%d %H:%M")}
(RES / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=float), encoding="utf-8")
if EXPORT_TO_SERVER and SERVER_MODELS.exists():
    shutil.copy(RES / "plate_det.pt", SERVER_MODELS / "plate_det.pt"); print("Đã chép vào", SERVER_MODELS)
else:
    print("Đã lưu", RES / "plate_det.pt", "(đặt EXPORT_TO_SERVER=1 để chép sang server). Notebook 4 dùng file này.")
''')
    nb.save("nb1_bienso_yolo.ipynb")


# ============================================================ NB2 / NB3: phân loại ô trống
OCC_PIP = 'subprocess.run([sys.executable, "-m", "pip", "install", "-q", "optuna"], check=True)'



def nb_occ(fname, nb_name, member, archs, titles):
    nb = NB()
    nb.md(rf"""
# Notebook {nb_name[2]} — Phân loại ô trống / có xe: {titles}

**Người phụ trách:** xem Bảng phân công nhiệm vụ trong báo cáo.

Bốn mô hình phân loại ô đỗ được chia cho 2 notebook (mỗi notebook 2 mô hình), dùng **cùng một quy trình** để so sánh được với nhau:
1. Tìm siêu tham số bằng **Optuna** (TPE + MedianPruner) trên 20k ảnh train / 6k ảnh val, mục tiêu val loss.
2. **Huấn luyện cuối** trên toàn bộ ~94k ảnh train: AdamW, cosine + warmup, AMP, EMA, dừng sớm theo val loss.
3. **Đánh giá**: tập test CNR-EXT (các ngày chưa thấy) với ngưỡng chọn trên val, camera chưa thấy CNRPark A/B,
   hiệu chỉnh xác suất (temperature scaling), số tham số, dung lượng, thời gian CPU cho 12 ô.
4. Xuất từng mô hình dạng TorchScript + `occupancy.json` đúng định dạng server (`DETECTOR=classifier`).

mAlexNet (mô hình cơ sở của bài báo CNRPark) có F1 thấp nhất ở bước sàng lọc nên không đưa vào.
Cuối notebook có bảng tổng hợp cả 4 mô hình (đọc kết quả của notebook còn lại nếu đã chạy).

> Máy cá nhân: chạy `python download_dataset.py` rồi `python build_cache.py` trước.
> **Kaggle** (GPU T4, Internet On): Add Input `iot-parking-code` và `iot-parking-occupancy` (cache ảnh + nhãn CNR-EXT).
> Không có dataset `iot-parking-occupancy` thì notebook tự tải CNRPark+EXT từ trang gốc (~1 GB, chậm hơn).
""")
    nb.code(KAGGLE_SETUP.replace("PIP", OCC_PIP))
    nb.code(r'''
import json, time, math, random, copy, gc, warnings
import numpy as np
import pandas as pd
import torch
import matplotlib.pyplot as plt
import optuna
from torch.utils.data import DataLoader
import parking_lib as pl

warnings.filterwarnings("ignore", category=UserWarning)
optuna.logging.set_verbosity(optuna.logging.WARNING)
plt.rcParams.update({"figure.dpi": 110, "axes.titleweight": "bold"})

NB_NAME = "''' + nb_name + r'''"
ARCHS = ''' + repr(archs) + r'''
''' + COMMON_PATHS + r'''
DATA = ROOT / "data"
if KAGGLE:
    idx = kaggle_find("index.npz")
    if idx is not None:                       # dataset iot-parking-occupancy: cache/ + CNR-EXT/LABELS
        DATA = idx.parent.parent
    elif not (DATA / "CNR-EXT" / "LABELS").is_dir():   # không có dataset: tải bản gốc (~1 GB)
        import download_dataset as dd
        dd.DATA.mkdir(exist_ok=True)
        for name, folder in dd.FILES.items():
            dd.extract(dd.download(name), folder)
        shutil.rmtree(dd.DATA / "raw", ignore_errors=True)
print("Dữ liệu:", DATA)
CFG = dict(
    img_size=128, batch=256, seed=42,
    # Windows tạo worker bằng spawn: mỗi worker nạp lại torch (~650 MB RAM) -> ít worker, chỉ loader train giữ worker sống
    workers=4 if os.name == "nt" else min(8, os.cpu_count()), eval_workers=2 if os.name == "nt" else 4,
    tune_train=20000, tune_val=6000, trials=8, trial_epochs=3,
    final_epochs=15, patience=4, ema_decay=0.999,
)
if SMOKE:
    CFG.update(tune_train=1024, tune_val=512, trials=2, trial_epochs=1, final_epochs=1)

def seed_all(s):
    random.seed(s); np.random.seed(s); torch.manual_seed(s); torch.cuda.manual_seed_all(s)

seed_all(CFG["seed"])
device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
torch.backends.cudnn.benchmark = True
print("Thiết bị:", device, torch.cuda.get_device_name(0) if device.type == "cuda" else "", "| torch", torch.__version__,
      "| SMOKE" if SMOKE else "")
print("Mô hình của notebook này:", ARCHS)
''')
    nb.md("## 1. Dữ liệu CNRPark+EXT")
    nb.code(r'''
CNR = DATA / "CNR-EXT" if (DATA / "CNR-EXT" / "LABELS").is_dir() else kaggle_find("LABELS").parent
train_df = pl.load_cnr_split(CNR, CNR / "LABELS" / "train.txt")
val_df   = pl.load_cnr_split(CNR, CNR / "LABELS" / "val.txt")
test_df  = pl.load_cnr_split(CNR, CNR / "LABELS" / "test.txt")
ab_df    = pl.load_cnrpark_ab(DATA / "CNRPark")
if SMOKE:
    train_df, val_df, test_df, ab_df = [d.sample(n, random_state=0).reset_index(drop=True)
                                        for d, n in [(train_df, 3000), (val_df, 1500), (test_df, 3000), (ab_df, 1000)]]
store = pl.JpegStore(DATA / "cache") if (DATA / "cache" / "index.npz").exists() else None
splits = {"train": train_df, "val": val_df, "test": test_df, "CNRPark A/B (camera mới)": ab_df}
summary = pd.DataFrame({k: d.label.value_counts().rename({0: "empty", 1: "occupied"}) for k, d in splits.items()}).T
summary["total"] = summary.sum(axis=1)
display(summary)
train_tf, eval_tf = pl.build_transforms(CFG["img_size"], strong=True)
''')
    nb.code(r'''
def loader(df, tf, bs=CFG["batch"], shuffle=False, train=False):
    """train=True: loader huấn luyện (nhiều worker, giữ worker giữa các epoch); còn lại: loader đánh giá (ít worker)."""
    w = CFG["workers"] if train else CFG["eval_workers"]
    return DataLoader(pl.PatchDataset(df, tf, store), batch_size=bs, shuffle=shuffle, num_workers=w,
                      pin_memory=device.type == "cuda", persistent_workers=train and w > 0, drop_last=shuffle)

def fit(arch, hp, train_loader, val_loader, epochs, trial=None, ema=False, verbose=True):
    """Huấn luyện, giữ trọng số có val loss thấp nhất, dừng sớm sau CFG['patience'] epoch không cải thiện."""
    model = pl.build_model(arch, dropout=hp["dropout"], pretrained=True).to(device).to(memory_format=torch.channels_last)
    opt = pl.make_optimizer(model, hp["lr"], hp["weight_decay"])
    steps = epochs * len(train_loader)
    sch = pl.cosine_with_warmup(opt, steps, max(1, int(steps * hp.get("warmup", 0.05))))
    scaler = torch.amp.GradScaler(enabled=device.type == "cuda")
    ema_m = pl.EMA(model, CFG["ema_decay"]) if ema else None
    hist, best, bad = [], None, 0
    for ep in range(epochs):
        t0 = time.time()
        tl, ta = pl.train_one_epoch(model, train_loader, opt, sch, scaler, device, hp["label_smoothing"], ema_m)
        evm = ema_m.model if ema_m else model
        p, y, vl = pl.predict(evm, val_loader, device)
        m = pl.binary_metrics(y, p)
        hist.append(dict(epoch=ep + 1, train_loss=tl, train_acc=ta, val_loss=vl, val_acc=m["accuracy"],
                         val_f1=m["f1"], sec=time.time() - t0))
        if verbose:
            print(f"  ep {ep + 1:>2} | train loss {tl:.4f} acc {ta:.4f} | val loss {vl:.4f} acc {m['accuracy']:.4f} "
                  f"f1 {m['f1']:.4f} | {hist[-1]['sec']:.0f}s")
        if best is None or vl < best[0]:
            best, bad = (vl, copy.deepcopy(evm.state_dict()), ep + 1), 0
        else:
            bad += 1
        if trial is not None:
            trial.report(vl, ep)
            if trial.should_prune():
                raise optuna.TrialPruned()
        if bad >= CFG["patience"]:
            if verbose: print("  dừng sớm")
            break
    evm.load_state_dict(best[1])
    return evm, pd.DataFrame(hist), best[2]

DEFAULT_HP = dict(lr=1e-3, weight_decay=1e-4, label_smoothing=0.05, dropout=0.2, warmup=0.05)
tune_train = train_df.sample(CFG["tune_train"], random_state=0)
tune_val = val_df.sample(CFG["tune_val"], random_state=0)
val_l = loader(val_df, eval_tf)
test_l = loader(test_df, eval_tf)
ab_l = loader(ab_df, eval_tf)
''')
    nb.md(r"""
## 2. Huấn luyện và đánh giá từng mô hình
Mỗi mô hình: Optuna → huấn luyện cuối → đánh giá → xuất. Kết quả của từng mô hình nằm trong `results/team/<notebook>/<mô hình>/`;
chạy lại notebook sẽ bỏ qua mô hình đã có `metrics.json` (xóa thư mục đó để train lại).
""")
    nb.code(r'''
def tune(arch):
    tl_cache = {}
    def tl_for(bs):
        if bs not in tl_cache:
            tl_cache[bs] = loader(tune_train, train_tf, bs=bs, shuffle=True, train=True)
        return tl_cache[bs]
    tv = loader(tune_val, eval_tf)
    def objective(trial):
        hp = dict(lr=trial.suggest_float("lr", 1e-4, 5e-3, log=True),
                  weight_decay=trial.suggest_float("weight_decay", 1e-6, 5e-2, log=True),
                  label_smoothing=trial.suggest_float("label_smoothing", 0.0, 0.15),
                  dropout=trial.suggest_float("dropout", 0.0, 0.5),
                  warmup=trial.suggest_float("warmup", 0.0, 0.15))
        bs = trial.suggest_categorical("batch", [128, 256])
        seed_all(CFG["seed"])
        model, _, _ = fit(arch, hp, tl_for(bs), tv, CFG["trial_epochs"], trial=trial, verbose=False)
        _, _, vl = pl.predict(model, tv, device)
        del model; torch.cuda.empty_cache()
        return vl
    study = optuna.create_study(direction="minimize", sampler=optuna.samplers.TPESampler(seed=CFG["seed"]),
                                pruner=optuna.pruners.MedianPruner(n_startup_trials=3, n_warmup_steps=1))
    study.enqueue_trial(dict(DEFAULT_HP, batch=CFG["batch"]))
    study.optimize(objective, n_trials=CFG["trials"], gc_after_trial=True)
    for dl in tl_cache.values():   # tắt worker của loader tìm siêu tham số trước khi huấn luyện cuối
        if getattr(dl, "_iterator", None) is not None:
            dl._iterator._shutdown_workers()
    tl_cache.clear(); del tv; gc.collect()
    return study

def nll(y, p):
    p = np.clip(p, 1e-7, 1 - 1e-7); return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))

def run_arch(arch):
    out = RES / arch; out.mkdir(exist_ok=True)
    if (out / "metrics.json").exists():
        print(arch, ": đã có kết quả, dùng lại"); return json.loads((out / "metrics.json").read_text(encoding="utf-8"))
    print("=" * 70, "\n", arch)
    t0 = time.time()
    study = tune(arch)
    study.trials_dataframe(attrs=("number", "value", "params", "state")).to_csv(out / "optuna_trials.csv", index=False)
    best_hp = {k: study.best_params[k] for k in ["lr", "weight_decay", "label_smoothing", "dropout", "warmup"]}
    BS = study.best_params["batch"]
    print("  Optuna:", len(study.trials), "thử nghiệm,", f"{(time.time() - t0) / 60:.1f} phút | tốt nhất", best_hp, "batch", BS)
    seed_all(CFG["seed"]); t1 = time.time()
    full_tl = loader(train_df, train_tf, bs=BS, shuffle=True, train=True)
    model, hist, best_ep = fit(arch, best_hp, full_tl, val_l, CFG["final_epochs"], ema=True)
    if getattr(full_tl, "_iterator", None) is not None:
        full_tl._iterator._shutdown_workers()
    del full_tl; gc.collect()
    train_min = (time.time() - t1) / 60
    hist.to_csv(out / "history.csv", index=False)
    p_val, y_val, _ = pl.predict(model, val_l, device)
    p_test, y_test, _ = pl.predict(model, test_l, device)
    p_ab, y_ab, _ = pl.predict(model, ab_l, device)
    thr = pl.best_threshold(y_val, p_val)
    zv = np.log(np.clip(p_val, 1e-7, 1 - 1e-7) / np.clip(1 - p_val, 1e-7, 1))
    grid = np.linspace(0.3, 4.0, 300)
    temp = float(grid[np.argmin([nll(y_val, 1 / (1 + np.exp(-zv / t))) for t in grid])])
    cpu_model = copy.deepcopy(model).float().cpu().eval().to(memory_format=torch.contiguous_format)
    torch.save(cpu_model.state_dict(), out / "model_state.pth")
    ex = torch.randn(12, 3, CFG["img_size"], CFG["img_size"])
    with torch.no_grad():
        ts = torch.jit.freeze(torch.jit.trace(cpu_model, ex))
    ts.save(str(out / "occupancy.pt"))
    tm, am = pl.binary_metrics(y_test, p_test, thr), pl.binary_metrics(y_ab, p_ab, thr)
    res = {"arch": arch, "params_M": pl.count_params(model) / 1e6, "size_MB": (out / "model_state.pth").stat().st_size / 2**20,
           "cpu_ms_12slots": pl.latency_ms(cpu_model, torch.device("cpu")), "best_epoch": int(best_ep),
           "epochs_run": len(hist), "train_minutes": train_min, "threshold": thr, "temperature": temp,
           "hyperparameters": best_hp, "batch": BS,
           "test": {k: float(v) for k, v in tm.items()}, "unseen_camera": {k: float(v) for k, v in am.items()}}
    meta = {"arch": arch, "img_size": CFG["img_size"], "mean": pl.MEAN, "std": pl.STD, "classes": pl.CLASSES,
            "threshold": thr, "temperature": temp, "hyperparameters": best_hp, "batch": BS, "best_epoch": int(best_ep),
            "dataset": "CNRPark+EXT (train split theo ngày)", "finetuned_on_custom": False,
            "test_metrics": {k: round(float(v), 5) for k, v in tm.items()},
            "unseen_camera_metrics": {k: round(float(v), 5) for k, v in am.items()},
            "created": time.strftime("%Y-%m-%d %H:%M"), "smoke": SMOKE}
    json.dump(meta, open(out / "occupancy.json", "w", encoding="utf-8"), indent=2, ensure_ascii=False)
    json.dump(res, open(out / "metrics.json", "w", encoding="utf-8"), indent=2, ensure_ascii=False)
    print(f"  test F1 {tm['f1']:.4f} | camera mới F1 {am['f1']:.4f} | {train_min:.1f} phút")
    del model, cpu_model, ts; gc.collect(); torch.cuda.empty_cache()
    return res

RESULTS = {arch: run_arch(arch) for arch in ARCHS}
''')
    nb.md("## 3. So sánh các mô hình")
    nb.code(r'''
def table(results):
    rows = []
    for a, r in results.items():
        rows.append({"mô hình": a, "tham số (triệu)": r["params_M"], "dung lượng (MB)": r["size_MB"],
                     "accuracy test": r["test"]["accuracy"], "F1 test": r["test"]["f1"], "ROC-AUC test": r["test"]["roc_auc"],
                     "F1 camera mới": r["unseen_camera"]["f1"], "CPU 12 ô (ms)": r["cpu_ms_12slots"],
                     "epoch tốt nhất": r["best_epoch"], "phút train": r["train_minutes"]})
    return pd.DataFrame(rows).set_index("mô hình")

mine = table(RESULTS); mine.to_csv(RES / "so_sanh.csv")
display(mine.style.format(precision=4))
fig, ax = plt.subplots(1, 2, figsize=(13, 4))
for a in ARCHS:
    h = pd.read_csv(RES / a / "history.csv")
    ax[0].plot(h.epoch, h.val_loss, "o-", label=a); ax[1].plot(h.epoch, h.val_f1, "o-", label=a)
ax[0].set_title("Val loss"); ax[1].set_title("Val F1")
for x in ax: x.set_xlabel("epoch"); x.legend()
plt.tight_layout(); plt.savefig(RES / "so_sanh.png", dpi=110); plt.show()
''')
    nb.code(r'''
# bảng tổng hợp 4 mô hình: đọc thêm kết quả notebook ô trống còn lại (nếu đã chạy)
allres = {}
for d in sorted(RES.parent.glob("nb*_otrong_*")):
    for m in d.glob("*/metrics.json"):
        allres[m.parent.name] = json.loads(m.read_text(encoding="utf-8"))
full = table(allres).sort_values("F1 test", ascending=False)
full.to_csv(RES.parent / "so_sanh_4_mo_hinh_o_trong.csv")
print(f"Đã có kết quả {len(full)}/4 mô hình ô trống")
display(full.style.format(precision=4).highlight_max(subset=["F1 test", "F1 camera mới"], color="#bbf7d0"))
if EXPORT_TO_SERVER and SERVER_MODELS.exists() and len(full) == 4:
    # mô hình nhanh nhất trong nhóm F1 test chênh ≤ 0,002 so với cao nhất (cùng luật chọn với notebook cũ)
    best = full[full["F1 test"] >= full["F1 test"].max() - 0.002].sort_values("CPU 12 ô (ms)").index[0]
    src = next(RES.parent.glob(f"nb*_otrong_*/{best}"))
    for f in ("occupancy.pt", "occupancy.json"):
        shutil.copy(src / f, SERVER_MODELS / f)
    print("Đã chép", best, "vào", SERVER_MODELS)
''')
    nb.save(fname)


# ============================================================ NB4: CRNN đọc ký tự
def nb_ocr():
    nb = NB()
    nb.md(r"""
# Notebook 4 — Đọc ký tự biển số: CRNN + CTC

**Người phụ trách:** xem Bảng phân công nhiệm vụ trong báo cáo.

- Mạng **CRNN**: CNN trích đặc trưng theo cột ảnh → BiLSTM → đầu ra **CTC** trên 31 ký hiệu (10 chữ số, 21 chữ cái biển VN).
- Biển 2 dòng được cắt đôi theo chiều cao rồi ghép ngang (ảnh xám 48×192) nên một mô hình đọc được cả hai loại biển.
- Dữ liệu: ảnh biển thật VNLP (chia theo biển số) **trộn biển tổng hợp** sinh mới mỗi epoch (đủ định dạng, giả lập ảnh
  nhỏ/mờ/nghiêng/nén của ESP32-CAM).
- Đánh giá: tập test VNLP, tập tổng hợp cố định, biển 1 dòng / 2 dòng, ngưỡng tin cậy, và **toàn quy trình** ảnh gốc → chuỗi
  biển với mô hình YOLO của **Notebook 1** (`results/team/nb1_bienso_yolo/plate_det.pt`; chưa có thì dùng `models/plate_det.pt`).

**Trên Kaggle** (GPU T4, Internet On): Add Input `iot-parking-code` (có sẵn `plate_det.pt` đang dùng trên server) và
`iot-parking-plates`.
""")
    nb.code(KAGGLE_SETUP.replace("PIP", 'subprocess.run([sys.executable, "-m", "pip", "install", "-q", "ultralytics==8.4.210"], check=True)'))
    nb.code(r'''
import json, random, time
import cv2
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import torch
from torch.utils.data import ConcatDataset, DataLoader
from ultralytics import YOLO

sys.path.insert(0, str(Path.cwd()))
import plate_lib as L

NB_NAME = "nb4_bienso_crnn"
''' + COMMON_PATHS + r'''
P = kaggle_find("plates.yaml").parent.parent if KAGGLE else ROOT / "data" / "plates"
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
CFG = dict(epochs=2 if SMOKE else 40, batch=256, lr=2e-3, synth_per_epoch=2000 if SMOKE else 40000,
           real_limit=2000 if SMOKE else None, width=1.0, patience=8, seed=42,
           workers=4 if os.name == "nt" else min(6, os.cpu_count() or 2), eval_workers=2)   # Windows: mỗi worker ~650 MB RAM
L.set_seed(CFG["seed"])
# YOLO để đánh giá toàn quy trình: kết quả Notebook 1 -> models/plate_det.pt -> bản có sẵn trong dataset mã nguồn (Kaggle)
DET = next((d for d in (RES.parent / "nb1_bienso_yolo" / "plate_det.pt", ROOT / "models" / "plate_det.pt",
                        ROOT / "plate_det.pt") if d.exists()), None)
assert DET is not None, "Không tìm thấy plate_det.pt"
print("Thiết bị:", DEVICE, torch.cuda.get_device_name(0) if DEVICE == "cuda" else "", "| YOLO dùng cho đánh giá:", DET,
      "| SMOKE" if SMOKE else "")
''')
    nb.md("## 1. Dữ liệu")
    nb.code(r'''
ocr = {s: pd.read_csv(P / "ocr" / f"{s}.csv") for s in ("train", "val", "test")}
display(pd.DataFrame({s: {"biển": len(d), "1 dòng": int((d.two_rows == 0).sum()), "2 dòng": int((d.two_rows == 1).sum())}
                      for s, d in ocr.items()}).T)
def items(df):
    return [(P / "ocr" / r.path, r.label, r.two_rows) for r in df.itertuples()]
real_train, real_val, real_test = items(ocr["train"]), items(ocr["val"]), items(ocr["test"])
if CFG["real_limit"]:
    real_train, real_val, real_test = real_train[:CFG["real_limit"]], real_val[:500], real_test[:500]
renderer = L.PlateRenderer(P / "generator")
train_ds = ConcatDataset([L.CropOCR(real_train, train=True), L.SyntheticOCR(CFG["synth_per_epoch"], renderer=renderer)])
def mk(ds, train):
    w = CFG["workers"] if train else CFG["eval_workers"]
    return DataLoader(ds, batch_size=CFG["batch"], shuffle=train, num_workers=w, collate_fn=L.collate,
                      worker_init_fn=L.worker_init, persistent_workers=train and w > 0, pin_memory=DEVICE == "cuda")
train_dl, val_dl, test_dl = mk(train_ds, True), mk(L.CropOCR(real_val, train=False), False), mk(L.CropOCR(real_test, train=False), False)
synth_test_dl = mk(L.SyntheticOCR(500 if SMOKE else 3000, seed=12345, renderer=renderer), False)
print(f"train: {len(real_train)} thật + {CFG['synth_per_epoch']} tổng hợp/epoch | val {len(real_val)} | test {len(real_test)}")
''')
    nb.md("## 2. Huấn luyện")
    nb.code(r'''
model = L.CRNN(width=CFG["width"]).to(DEVICE)
print("Tham số:", round(sum(p.numel() for p in model.parameters()) / 1e6, 2), "triệu")
opt = torch.optim.AdamW(model.parameters(), lr=CFG["lr"], weight_decay=1e-4)
sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=CFG["lr"], total_steps=CFG["epochs"] * len(train_dl), pct_start=0.1)
scaler = torch.amp.GradScaler(enabled=DEVICE == "cuda")
best_acc, history, bad = -1, [], 0
for ep in range(CFG["epochs"]):
    model.train(); t0 = time.time(); tot = n = 0
    for x, tg, ln, _ in train_dl:
        x, tg, ln = x.to(DEVICE, non_blocking=True), tg.to(DEVICE), ln.to(DEVICE)
        with torch.autocast(DEVICE, dtype=torch.float16, enabled=DEVICE == "cuda"):
            logits = model(x)
        loss = L.ctc_loss(logits, tg, ln)
        opt.zero_grad(set_to_none=True); scaler.scale(loss).backward()
        scaler.unscale_(opt); torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
        scaler.step(opt); scaler.update(); sched.step()
        tot += loss.item() * len(x); n += len(x)
    vm, _ = L.evaluate_ocr(model, val_dl, DEVICE)
    history.append({"epoch": ep + 1, "train_loss": tot / n, **{f"val_{k}": v for k, v in vm.items()}, "sec": time.time() - t0})
    print(f"epoch {ep + 1:2d}  loss {tot / n:.4f}  val acc {vm['accuracy']:.4f}  CER {vm['cer']:.4f}  ({time.time() - t0:.0f}s)")
    if vm["accuracy"] > best_acc:
        best_acc, bad = vm["accuracy"], 0; torch.save(model.state_dict(), RES / "plate_ocr_best.pth")
    else:
        bad += 1
        if bad >= CFG["patience"]: print("dừng sớm"); break
hist = pd.DataFrame(history); hist.to_csv(RES / "history.csv", index=False)
fig, ax = plt.subplots(1, 2, figsize=(12, 3.5))
hist.plot(x="epoch", y=["train_loss", "val_loss"], ax=ax[0], title="CTC loss")
hist.plot(x="epoch", y=["val_accuracy"], ax=ax[1], title="Đúng cả biển (val)")
plt.tight_layout(); plt.savefig(RES / "ocr_curves.png", dpi=110); plt.show()
''')
    nb.md("## 3. Đánh giá")
    nb.code(r'''
model.load_state_dict(torch.load(RES / "plate_ocr_best.pth", map_location=DEVICE))
tm, rows = L.evaluate_ocr(model, test_dl, DEVICE)
sm, _ = L.evaluate_ocr(model, synth_test_dl, DEVICE)
res = pd.DataFrame(rows, columns=["label", "pred", "conf"])
res["two_rows"] = [it[2] for it in real_test[:len(res)]]; res["ok"] = res.label == res.pred
by_type = res.groupby(res.two_rows.map({0: "1 dòng", 1: "2 dòng"})).ok.mean()
cpu_model = L.CRNN(width=CFG["width"]).eval(); cpu_model.load_state_dict(model.state_dict())
x = torch.zeros(1, 1, 48, 192)
with torch.no_grad():
    for _ in range(5): cpu_model(x)
    t = time.perf_counter()
    for _ in range(50): cpu_model(x)
ocr_metrics = {"test_accuracy": tm["accuracy"], "test_cer": tm["cer"], "synthetic_accuracy": sm["accuracy"],
               "acc_1row": float(by_type.get("1 dòng", np.nan)), "acc_2row": float(by_type.get("2 dòng", np.nan)),
               "cpu_ms_per_plate": (time.perf_counter() - t) / 50 * 1000}
display(pd.Series(ocr_metrics).round(4))
cov = pd.DataFrame([{"ngưỡng": t, "tỉ lệ chấp nhận": (res.conf >= t).mean(), "đúng trong số chấp nhận": res[res.conf >= t].ok.mean()}
                    for t in (0.0, 0.3, 0.5, 0.7, 0.9)])
display(cov.round(4)); cov.to_csv(RES / "ocr_confidence.csv", index=False)
''')
    nb.code(r'''
# toàn quy trình như server: YOLO (Notebook 1) -> cắt biển có lề -> CRNN -> sửa nhầm chữ/số -> kiểm định dạng
srv = Path(r"C:\Users\OS\OneDrive - The University of Technology\IOT_CKY\pc_server")
if (srv / "app" / "plates.py").exists():   # dùng đúng hàm hậu xử lý của server
    sys.path.insert(0, str(srv))
    from app.plates import fix_plate
else:                                       # Kaggle: bản sao giống hệt trong plate_lib
    fix_plate = L.fix_plate
det = YOLO(DET); e2e = []
crop_label = {Path(r.path).stem: (r.label, r.two_rows) for r in ocr["test"].itertuples()}
for p in sorted((P / "det" / "images" / "test").glob("vnlp_*.jpg"))[: (100 if SMOKE else 1500)]:
    gt = crop_label.get(p.stem)
    if not gt: continue
    im = cv2.imread(str(p)); h, w = im.shape[:2]
    r = det.predict(im, imgsz=640, conf=0.35, verbose=False)[0]
    pred, conf = "", 0.0
    if len(r.boxes):
        b = r.boxes[int(r.boxes.conf.argmax())]
        x1, y1, x2, y2 = b.xyxy[0].tolist(); px, py = (x2 - x1) * .06, (y2 - y1) * .10
        crop = im[int(max(0, y1 - py)):int(min(h, y2 + py)), int(max(0, x1 - px)):int(min(w, x2 + px))]
        with torch.no_grad():
            out = L.decode(cpu_model(torch.from_numpy(L.ocr_input(crop, two_rows=int(b.cls[0]) == 1))[None, None]))[0]
        pred, conf = fix_plate(out[0]), out[1] * float(b.conf[0])
    e2e.append({"label": gt[0], "pred": pred, "conf": conf, "ok": pred == gt[0]})
e2e = pd.DataFrame(e2e)
e2e_metrics = {"end_to_end_accuracy": e2e.ok.mean(), "found_plate": (e2e.pred != "").mean(),
               "acc_when_conf>=0.5": e2e[e2e.conf >= .5].ok.mean(), "accepted_conf>=0.5": (e2e.conf >= .5).mean()}
display(pd.Series(e2e_metrics).round(4))
''')
    nb.md("## 4. Xuất mô hình")
    nb.code(r'''
meta = {**L.OCR_META, "alphabet": L.ALPHABET, "arch": f"CRNN(width={CFG['width']}) + CTC", "det_arch": DET.name,
        "ocr_metrics": ocr_metrics, "e2e_metrics": e2e_metrics,
        "datasets": ["VNLP (fict-labs)", "LP_detection (trungdinh22)", "biển tổng hợp (font NNDam)"],
        "created": time.strftime("%Y-%m-%d %H:%M"), "smoke": SMOKE}
nb1 = RES.parent / "nb1_bienso_yolo" / "summary.json"
if nb1.exists():   # gắn chỉ số của mô hình phát hiện được chọn ở Notebook 1 (server hiện trên trang Thiết bị & AI)
    s = json.loads(nb1.read_text(encoding="utf-8")); c = next(r for r in s["comparison"] if r["mô hình"] == s["chosen"])
    meta.update(det_arch=s["chosen"] + ".pt", det_metrics={"precision": c["precision"], "recall": c["recall"], "mAP50": c["mAP50"],
                "mAP50-95": c["mAP50-95"], "cpu_ms_1024x768": c["CPU (ms/ảnh 1024x768)"]})
meta = json.loads(json.dumps(meta, default=float))
L.export_ocr(cpu_model, RES / "plate_ocr.pt", meta)
ts = torch.jit.load(str(RES / "plate_ocr.pt")); x = torch.randn(4, 1, 48, 192)
with torch.no_grad(): assert torch.allclose(ts(x), cpu_model(x), atol=1e-4)
(RES / "metrics.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
if EXPORT_TO_SERVER and SERVER_MODELS.exists():
    for f in ("plate_ocr.pt", "plate_ocr.json"): shutil.copy(RES / f, SERVER_MODELS / f)
    if (RES.parent / "nb1_bienso_yolo" / "plate_det.pt").exists():
        shutil.copy(RES.parent / "nb1_bienso_yolo" / "plate_det.pt", SERVER_MODELS / "plate_det.pt")
    print("Đã chép vào", SERVER_MODELS, "-> dashboard: Thiết bị -> Nạp lại mô hình")
else:
    print("Đã lưu", RES / "plate_ocr.pt", "+ .json (đặt EXPORT_TO_SERVER=1 để chép sang server)")
''')
    nb.save("nb4_bienso_crnn.ipynb")


if __name__ == "__main__":
    nb_yolo()
    nb_occ("nb2_otrong_mobilenet.ipynb", "nb2_otrong_mobilenet", 2,
           ["mobilenet_v3_small", "mobilenet_v3_large"], "MobileNetV3-Small và MobileNetV3-Large")
    nb_occ("nb3_otrong_efficientnet_resnet.ipynb", "nb3_otrong_efficientnet_resnet", 3,
           ["efficientnet_b0", "resnet18"], "EfficientNet-B0 và ResNet18")
    nb_ocr()
