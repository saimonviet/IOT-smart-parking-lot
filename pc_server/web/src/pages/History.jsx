import { useEffect, useState } from 'react'
import { ChevronLeft, ChevronRight, Download, Trash2 } from 'lucide-react'
import { useAuth } from '../App.jsx'
import { api, tokenUrl } from '../api'
import { fmtDuration, fmtPlate, fmtTime, money } from '../utils'
import { useLayout } from '../useLayout'

const SIZE = 15

export default function History() {
  const [filters, setFilters] = useState({ slot: '', status: '', date_from: '', date_to: '' })
  const [page, setPage] = useState(1)
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(false)
  const { layout, label } = useLayout()
  const { user } = useAuth()
  const [reload, setReload] = useState(0)
  const [msg, setMsg] = useState(null)

  const params = () => Object.fromEntries(Object.entries(filters).filter(([, v]) => v))

  useEffect(() => {
    let alive = true
    setLoading(true)
    const q = new URLSearchParams({ page, size: SIZE, ...params() })
    api('/history?' + q).then((d) => alive && setData(d)).finally(() => alive && setLoading(false))
    return () => { alive = false }
  }, [page, filters, reload])

  const set = (k) => (e) => { setPage(1); setFilters({ ...filters, [k]: e.target.value }) }
  const resetHistory = async () => {
    const text = 'Xóa toàn bộ lịch sử đỗ xe?' + String.fromCharCode(10, 10)
      + 'Xóa các lượt đỗ đã rời ô (thống kê doanh thu, biểu đồ cũng mất theo). '
      + 'Giữ lại các ô đang có xe. Không thể hoàn tác.'
    if (!window.confirm(text)) return
    try {
      const r = await api('/history/reset', { method: 'POST' })
      setMsg({ ok: true, text: `Đã xóa ${r.sessions} lượt đỗ` })
      setPage(1)
      setReload((n) => n + 1)
    } catch (e) {
      setMsg({ ok: false, text: e.message })
    }
  }
  const pages = data ? Math.max(1, Math.ceil(data.total / SIZE)) : 1

  return (
    <>
      <div className="page-head">
        <div>
          <h2>Lịch sử đỗ xe</h2>
          <p className="muted">Mỗi dòng là một lượt đỗ, được ghi tự động khi camera thấy xe vào/ra ô.</p>
        </div>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          <a className="btn" href={tokenUrl('/history/export.csv', params())}><Download size={16} /> Xuất CSV</a>
          {user?.role === 'admin' && (
            <button className="btn btn-danger" onClick={resetHistory} title="Xóa lượt đỗ đã rời ô; giữ ô đang có xe">
              <Trash2 size={16} /> Xóa lịch sử đỗ xe
            </button>
          )}
        </div>
      </div>
      {msg && <div className={msg.ok ? 'notice notice-ok' : 'notice'}>{msg.text}</div>}

      <div className="card filters">
        <label>Ô đỗ
          <select value={filters.slot} onChange={set('slot')}>
            <option value="">Tất cả</option>
            {layout?.slots.map((s) => <option key={s.id} value={s.id}>Ô {s.label ?? s.id}</option>)}
          </select>
        </label>
        <label>Trạng thái
          <select value={filters.status} onChange={set('status')}>
            <option value="">Tất cả</option>
            <option value="active">Đang đỗ</option>
            <option value="done">Đã rời</option>
          </select>
        </label>
        <label>Từ ngày<input type="date" value={filters.date_from} onChange={set('date_from')} /></label>
        <label>Đến ngày<input type="date" value={filters.date_to} onChange={set('date_to')} /></label>
        <div className="filter-sum">
          <div><span className="muted small">Số lượt</span><b>{data?.total ?? '…'}</b></div>
          <div><span className="muted small">Doanh thu</span><b>{data ? money(data.revenue) : '…'}</b></div>
        </div>
      </div>

      <div className={`card table-card ${loading ? 'loading' : ''}`}>
        <table>
          <thead>
            <tr><th>#</th><th>Ô</th><th>Biển số</th><th>Giờ vào</th><th>Giờ ra</th><th>Thời gian đỗ</th><th>Phí</th><th>Nguồn</th></tr>
          </thead>
          <tbody>
            {data?.items.map((r) => (
              <tr key={r.id}>
                <td className="muted">{r.id}</td>
                <td><span className="slot-chip">{label(r.slot_id)}</span></td>
                <td>{r.plate ? <span className="plate">{fmtPlate(r.plate)}</span> : <span className="muted">—</span>}</td>
                <td>{fmtTime(r.entry_at)}</td>
                <td>{r.exit_at ? fmtTime(r.exit_at) : <span className="badge badge-occupied">Đang đỗ</span>}</td>
                <td>{fmtDuration(r.duration_s)}</td>
                <td>{r.fee != null ? money(r.fee) : '—'}</td>
                <td className="muted">{r.source === 'manual' ? 'Đặt tay' : 'Camera'}</td>
              </tr>
            ))}
            {data && data.items.length === 0 && <tr><td colSpan="8" className="empty">Không có dữ liệu phù hợp</td></tr>}
          </tbody>
        </table>
        <div className="pager">
          <span className="muted small">Trang {page}/{pages}</span>
          <button className="icon-btn" disabled={page <= 1} onClick={() => setPage(page - 1)}><ChevronLeft size={18} /></button>
          <button className="icon-btn" disabled={page >= pages} onClick={() => setPage(page + 1)}><ChevronRight size={18} /></button>
        </div>
      </div>
    </>
  )
}
