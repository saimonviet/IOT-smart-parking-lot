/** Phần thu phí ở cổng ra (dùng trong trang Xe ra vào): camera ESP32 trực tiếp + báo xe đang chờ,
 *  xe chờ thanh toán + mã VietQR, tổng thu hôm nay. */
import { useEffect, useState } from 'react'
import { BellRing, Banknote, CheckCircle2, Landmark, QrCode, Undo2, Video, VideoOff, Wallet, X } from 'lucide-react'
import { api, tokenUrl } from '../api'
import { fmtDuration, fmtTime, money } from '../utils'

export const PAY_TEXT = { transfer: 'chuyển khoản', cash: 'tiền mặt', manual: 'quản lý kết thúc' }
const img = (path) => (path ? tokenUrl(`/plates/img/${path}`) : null)

/** Cài tài khoản nhận tiền (in vào mã VietQR). Chỉ quản lý sửa được. */
export function BankForm({ onSaved, onClose }) {
  const [banks, setBanks] = useState([])
  const [cfg, setCfg] = useState(null)
  const [err, setErr] = useState(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    api('/payments/config').then((d) => { setBanks(d.banks); setCfg(d.config) }).catch((e) => setErr(e.message))
  }, [])

  const set = (k) => (e) => setCfg({ ...cfg, [k]: e.target.value })
  const known = banks.some((b) => b.bin === cfg?.bank_bin)

  const save = async (e) => {
    e.preventDefault()
    setBusy(true)
    setErr(null)
    try { await api('/payments/config', { method: 'PUT', body: cfg }); onSaved() } catch (e2) { setErr(e2.message) } finally { setBusy(false) }
  }

  if (!cfg) return <section className="card">{err ? <div className="notice">{err}</div> : 'Đang tải…'}</section>
  return (
    <section className="card">
      <div className="card-head">
        <h3><Landmark size={18} /> Tài khoản nhận tiền</h3>
        <button className="icon-btn" onClick={onClose} title="Đóng"><X size={18} /></button>
      </div>
      <p className="muted small" style={{ margin: '0 0 12px' }}>
        Mã QR tạo theo chuẩn VietQR (NAPAS 247): khách quét bằng app ngân hàng bất kỳ là có sẵn người nhận, số tiền và nội dung.
      </p>
      <form className="pay-form" onSubmit={save}>
        <label>Ngân hàng
          <select value={known ? cfg.bank_bin : (cfg.bank_bin ? 'other' : '')}
            onChange={(e) => setCfg({ ...cfg, bank_bin: e.target.value === 'other' ? '' : e.target.value })}>
            <option value="">— Chọn ngân hàng —</option>
            {banks.map((b) => <option key={b.bin} value={b.bin}>{b.name} ({b.code})</option>)}
            <option value="other">Ngân hàng khác (nhập mã BIN)</option>
          </select>
        </label>
        {!known && <label>Mã BIN (6 số)<input value={cfg.bank_bin} onChange={set('bank_bin')} placeholder="970xxx" /></label>}
        <label>Số tài khoản<input value={cfg.account_no} onChange={set('account_no')} placeholder="0123456789" /></label>
        <label>Tên chủ tài khoản (hiện cho nhân viên đối chiếu)<input value={cfg.account_name} onChange={set('account_name')} placeholder="NGUYEN VAN A" /></label>
        <label>Tiền tố nội dung chuyển khoản<input value={cfg.memo_prefix} onChange={set('memo_prefix')} placeholder="GUIXE" maxLength={10} /></label>
        <button className="btn btn-primary" disabled={busy}>Lưu</button>
      </form>
      {err && <div className="notice" style={{ marginTop: 12 }}>{err}</div>}
    </section>
  )
}

/** Một xe đang đứng ở cổng ra chờ trả tiền: thông tin lượt + mã QR + nút xác nhận. */
function PendingCard({ v, bank, label, onAct, onView }) {
  const [busy, setBusy] = useState(false)
  const run = async (fn) => { setBusy(true); try { await onAct(fn) } finally { setBusy(false) } }
  const confirm = (method) => {
    const text = method === 'cash' ? 'tiền mặt' : 'chuyển khoản (đã thấy tiền về tài khoản)'
    if (window.confirm(`Xác nhận đã thu ${money(v.fee)} của xe ${v.display} bằng ${text}?\nRào cổng ra sẽ mở ngay.`))
      run(() => api(`/payments/${v.id}/confirm`, { method: 'POST', body: { method } }))
  }
  const cancel = () => {
    if (window.confirm(`Hủy thu phí xe ${v.display}? Xe vẫn tính là đang trong bãi, lần ra sau tính phí lại.`))
      run(() => api(`/payments/${v.id}/cancel`, { method: 'POST' }))
  }

  return (
    <article className="pay-card">
      <div className="pay-info">
        <div className="pay-plate"><span className="plate plate-lg">{v.display}</span><span className="muted small">lượt #{v.id}</span></div>
        <div className="pay-fee">{money(v.fee)}</div>
        <dl className="pay-dl">
          <dt>Vào lúc</dt><dd>{fmtTime(v.entry_at)}</dd>
          <dt>Tới cổng ra</dt><dd>{fmtTime(v.exit_req_at)}</dd>
          <dt>Thời gian gửi</dt><dd>{fmtDuration(v.duration_s)}</dd>
          {v.slot_id && <><dt>Ô đỗ</dt><dd><span className="slot-chip">{label(v.slot_id)}</span></dd></>}
        </dl>
        <div className="pay-thumbs">
          {[['Ảnh vào', v.entry_img], ['Ảnh ra', v.exit_img]].map(([t, p]) => (
            <figure key={t}>
              {p ? <img className="plate-thumb" src={img(p)} alt={t} onClick={() => onView(p)} /> : <div className="plate-thumb empty-thumb">—</div>}
              <figcaption className="muted small">{t}</figcaption>
            </figure>
          ))}
        </div>
      </div>

      <div className="pay-qr">
        {bank.ready ? (
          <>
            <img src={tokenUrl(`/payments/${v.id}/qr.svg`, { f: v.fee })} alt="Mã VietQR" />
            <div className="small"><b>{bank.name}</b> · {bank.account_no}</div>
            {bank.account_name && <div className="muted small">{bank.account_name}</div>}
            <div className="muted small">Nội dung: <code>{v.memo}</code></div>
          </>
        ) : (
          <div className="pay-noqr muted small"><QrCode size={40} /><div>Chưa cài tài khoản nhận tiền — chỉ thu tiền mặt được.</div></div>
        )}
      </div>

      <div className="pay-actions">
        <button className="btn btn-primary" disabled={busy || !bank.ready} onClick={() => confirm('transfer')}>
          <CheckCircle2 size={16} /> Đã nhận chuyển khoản
        </button>
        <button className="btn" disabled={busy} onClick={() => confirm('cash')}><Banknote size={16} /> Thu tiền mặt</button>
        <button className="btn btn-ghost btn-danger" disabled={busy} onClick={cancel} title="Xe quay lại bãi / nhận nhầm xe">
          <Undo2 size={16} /> Hủy
        </button>
      </div>
    </article>
  )
}

/** Camera ESP32-CAM trực tiếp ở cổng + báo có xe đang chờ. Luồng chỉ mở khi có xe chờ (tự bật) hoặc khi bấm
 *  "Xem camera"; tắt đi thì server đóng luồng của ESP32. */
function GateCamera({ cam, pending }) {
  const scanOut = cam?.scanning?.out
  const scanIn = cam?.scanning?.in
  const waiting = Boolean(scanOut || scanIn || pending > 0)
  const [manual, setManual] = useState(null)   // null = tự động theo xe chờ; true/false = người dùng bật/tắt
  const [key, setKey] = useState(0)
  const [failed, setFailed] = useState(false)
  const on = cam?.live && (manual ?? waiting)

  useEffect(() => { if (!waiting) setManual(null) }, [waiting])   // hết xe chờ -> quay lại chế độ tự động
  useEffect(() => { setFailed(false) }, [on])

  const lines = []
  if (scanOut) lines.push('Có xe đang chờ ở cổng ra — đang đọc biển số…')
  if (scanIn) lines.push('Có xe đang chờ ở cổng vào — đang đọc biển số…')
  if (pending > 0) lines.push(`Có ${pending} xe đang chờ thanh toán ở cổng ra`)

  return (
    <section className={'card gatecam' + (waiting ? ' gatecam-alert' : '')}>
      <div className="card-head">
        <h3><Video size={18} /> Camera cổng (ESP32-CAM)</h3>
        <div className="btn-row">
          {on && cam?.stream?.active && <span className="muted small">{cam.stream.fps} khung/s</span>}
          {cam?.live && (
            <button className="btn" onClick={() => { setManual(!on); setKey(Date.now()) }}>
              {on ? <><VideoOff size={15} /> Tắt camera</> : <><Video size={15} /> Xem camera</>}
            </button>
          )}
        </div>
      </div>
      {waiting
        ? <div className="gatecam-banner"><BellRing size={20} /><div>{lines.map((t) => <div key={t}>{t}</div>)}</div></div>
        : <div className="muted small">Không có xe nào đang chờ ở cổng.</div>}
      <div className="gatecam-view">
        {!cam?.live ? (
          <div className="cam-off"><VideoOff size={28} /><span className="muted small">Chưa cấu hình ESP32-CAM (trang Thiết bị)</span></div>
        ) : on && !failed ? (
          <img src={tokenUrl('/plate-cam/stream', { t: key })} alt="ESP32-CAM trực tiếp" onError={() => setFailed(true)} />
        ) : (
          <div className="cam-off">
            <VideoOff size={28} />
            <span className="muted small">
              {failed ? `Không mở được luồng ESP32-CAM${cam?.stream?.error ? ': ' + cam.stream.error : ''}`
                : 'Camera đang nghỉ — tự bật khi có xe tới cổng'}
            </span>
          </div>
        )}
      </div>
    </section>
  )
}

/** Tổng thu hôm nay + camera cổng + danh sách xe đang chờ trả tiền ở cổng ra. */
export function PaymentSection({ data, cam, isAdmin, label, onAct, onView }) {
  const today = data?.today ?? {}
  const sum = (k) => Object.entries(today).filter(([m]) => !k || m === k).reduce((a, [, v]) => a + v.total, 0)
  const count = Object.values(today).reduce((a, v) => a + v.count, 0)
  return (
    <>
      {data && !data.required && (
        <div className="notice">Đang tắt bắt buộc thanh toán (PAY_REQUIRED=0): cổng ra khớp biển là mở rào, phí chỉ được ghi lại.</div>
      )}
      {data?.required && !data.bank.ready && (
        <div className="notice">Chưa cài tài khoản nhận tiền nên chưa tạo được mã QR.{isAdmin ? ' Bấm "Tài khoản nhận tiền" để cài.' : ' Báo quản lý cài đặt.'}</div>
      )}
      <div className="grid-kpi">
        <div className="card kpi"><div className="stat-label">Thu hôm nay</div><div className="kpi-value">{money(sum())}</div></div>
        <div className="card kpi"><div className="stat-label">Chuyển khoản</div><div className="kpi-value">{money(sum('transfer'))}</div></div>
        <div className="card kpi"><div className="stat-label">Tiền mặt</div><div className="kpi-value">{money(sum('cash'))}</div></div>
        <div className="card kpi"><div className="stat-label">Lượt xe ra hôm nay</div><div className="kpi-value">{count}</div></div>
      </div>
      <GateCamera cam={cam} pending={data?.pending.length ?? 0} />
      <section className={'card' + (data?.pending.length ? ' pay-alert' : '')}>
        <div className="card-head">
          <h3><Wallet size={18} /> Chờ thanh toán ở cổng ra</h3>
          <span className="muted small">{data?.pending.length ?? '…'} xe{data && !data.pi_online ? ' · Raspberry Pi offline: xác nhận xong phải mở rào tay' : ''}</span>
        </div>
        {data?.pending.map((v) => (
          <PendingCard key={v.id} v={v} bank={data.bank} label={label} onAct={onAct} onView={onView} />
        ))}
        {data && data.pending.length === 0 && <div className="empty small">Không có xe nào đang chờ ở cổng ra</div>}
      </section>
    </>
  )
}
