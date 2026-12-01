"use client";

import { useCallback, useEffect, useState } from "react";
import { ErrorText } from "@/components/Notice";
import {
  api, type AccessRow, type AdminOverview, type AdminUser, type AgentStats, type LoginRow, type PageStat, type RouteStat,
} from "@/lib/api";
import { useSession } from "@/lib/session";

const HOURS = [1, 6, 24, 168];
const ms = (v: number | null | undefined) => (v === null || v === undefined ? "–" : v >= 1000 ? `${(v / 1000).toFixed(1)} s` : `${Math.round(v)} ms`);
const tone = (v: number | null | undefined) => (v !== null && v !== undefined && v > 1000 ? "bad" : v !== null && v !== undefined && v > 300 ? "warn" : "");
const when = (iso: string) => new Date(iso).toLocaleString("vi-VN", { hour12: false });

/** Vì sao request này chậm: so thời gian tới byte đầu với tổng thời gian. */
function whyRoute(r: RouteStat): string {
  if ((r.p95_ms ?? 0) < 300) return "Bình thường";
  if (r.errors_5xx > 0) return "Có lỗi máy chủ (5xx), xem dòng lỗi bên dưới";
  const first = r.ttfb_p95_ms ?? 0;
  const total = r.p95_ms ?? 0;
  if (total > 2000 && total - first > first) return "Phản hồi dạng luồng: phần lớn thời gian là mô hình ngôn ngữ đang viết (bình thường với /chat)";
  if (first > 0.8 * total) return "Máy chủ xử lý lâu trước khi trả byte đầu: tính toán hoặc truy vấn chậm";
  return "Tải chậm đều, kiểm tra truy vấn cơ sở dữ liệu";
}

/** Vì sao trang này chậm: so phần chờ dữ liệu với tổng thời gian. */
function whyPage(p: PageStat): string {
  const total = p.total_p95_ms ?? 0;
  if (total < 1000) return "Bình thường";
  const data = p.data_p95_ms ?? 0;
  if ((p.nav_p95_ms ?? 0) > 0.6 * total) return "Chậm ở lần tải đầu: trình duyệt tải mã trang";
  if (data > 0.7 * total) return `Chờ API: ${p.slowest_api ?? "?"} chậm nhất (${ms(p.slowest_api_ms)}), gọi ${p.avg_api_calls ?? "?"} request`;
  if ((p.avg_api_calls ?? 0) >= 5) return `Gọi quá nhiều request (${p.avg_api_calls}), nên gom lại`;
  return "Chậm ở phía trình duyệt (vẽ giao diện), không phải API";
}

function Stat({ label, value, cls = "" }: { label: string; value: React.ReactNode; cls?: string }) {
  return (
    <div className={`stat ${cls}`}>
      <div className="stat-v">{value}</div>
      <div className="muted">{label}</div>
    </div>
  );
}

export default function AdminPage() {
  const { user } = useSession();
  const [hours, setHours] = useState(24);
  const [auto, setAuto] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [ov, setOv] = useState<AdminOverview | null>(null);
  const [routes, setRoutes] = useState<RouteStat[]>([]);
  const [pages, setPages] = useState<PageStat[]>([]);
  const [agents, setAgents] = useState<AgentStats | null>(null);
  const [users, setUsers] = useState<AdminUser[]>([]);
  const [logins, setLogins] = useState<LoginRow[]>([]);
  const [access, setAccess] = useState<AccessRow[]>([]);
  const [userId, setUserId] = useState<number | undefined>();
  const [patientId, setPatientId] = useState("");
  const [route, setRoute] = useState("");
  const [minMs, setMinMs] = useState("");
  const [errorsOnly, setErrorsOnly] = useState(false);

  const load = useCallback(async () => {
    try {
      const [o, r, p, a, u, l, x] = await Promise.all([
        api.adminOverview(hours), api.adminRoutes(hours), api.adminPages(hours), api.adminAgents(), api.adminUsers(),
        api.adminLogins(hours),
        api.adminAccess(hours, { userId, patientId: Number(patientId) || undefined, route: route.trim() || undefined,
                                 minMs: Number(minMs) || undefined, errorsOnly }),
      ]);
      setOv(o); setRoutes(r); setPages(p); setAgents(a); setUsers(u); setLogins(l); setAccess(x);
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, [hours, userId, patientId, route, minMs, errorsOnly]);

  useEffect(() => { if (user.is_admin) void load(); }, [load, user.is_admin]);
  useEffect(() => {
    if (!auto || !user.is_admin) return;
    const t = setInterval(() => void load(), 15000);
    return () => clearInterval(t);
  }, [auto, load, user.is_admin]);

  if (!user.is_admin) {
    return (
      <div className="card">
        <h2>Quản trị</h2>
        <p className="muted">Tài khoản này không có quyền quản trị. Quản trị viên được khai báo trong biến môi trường DIACARE_ADMIN_EMAILS của máy chủ API.</p>
      </div>
    );
  }

  return (
    <div className="stack">
      <div className="card">
        <h2>Quản trị: theo dõi hoạt động</h2>
        <p className="muted">Chỉ hiện siêu dữ liệu (ai, hồ sơ số mấy, đường dẫn, thời gian). Nội dung câu hỏi, số đo và tên hồ sơ không được ghi lại.</p>
        <div className="row">
          <label>Khoảng thời gian{" "}
            <select value={hours} onChange={(e) => setHours(Number(e.target.value))}>
              {HOURS.map((h) => <option key={h} value={h}>{h < 24 ? `${h} giờ` : `${h / 24} ngày`}</option>)}
            </select>
          </label>
          <label className="check"><input type="checkbox" checked={auto} onChange={(e) => setAuto(e.target.checked)} /> Tự làm mới 15 giây</label>
          <button className="btn-ghost" onClick={() => void load()}>Làm mới</button>
        </div>
        <ErrorText error={error} />
      </div>

      {ov && (
        <div className="stats">
          <Stat label="request" value={ov.requests} />
          <Stat label="p95" value={ms(ov.p95_ms)} cls={tone(ov.p95_ms)} />
          <Stat label="chậm hơn 1 giây" value={ov.slow_over_1s} cls={ov.slow_over_1s ? "warn" : ""} />
          <Stat label="lỗi 5xx" value={ov.errors_5xx} cls={ov.errors_5xx ? "bad" : ""} />
          <Stat label="người dùng hoạt động" value={ov.active_users} />
          <Stat label="đăng nhập đúng / sai" value={`${ov.logins_ok} / ${ov.logins_failed}`} cls={ov.logins_failed > 5 ? "warn" : ""} />
          <Stat label="lượt mở trang" value={ov.page_views} />
        </div>
      )}

      <div className="card">
        <h2>Request chậm nhất (theo p95)</h2>
        <div className="table-wrap"><table>
          <thead><tr><th>Đường dẫn</th><th>Số lần</th><th>p50</th><th>p95</th><th>Tối đa</th><th>Lỗi 5xx / 4xx</th><th>Vì sao</th></tr></thead>
          <tbody>{routes.slice(0, 15).map((r) => (
            <tr key={r.method + r.route}>
              <td><code>{r.method} {r.route}</code></td><td>{r.count}</td><td>{ms(r.p50_ms)}</td>
              <td className={tone(r.p95_ms)}>{ms(r.p95_ms)}</td><td>{ms(r.max_ms)}</td>
              <td>{r.errors_5xx} / {r.errors_4xx}</td><td className="muted">{whyRoute(r)}</td>
            </tr>))}</tbody>
        </table></div>
        {routes.length === 0 && <p className="muted">Chưa có request nào trong khoảng này.</p>}
      </div>

      <div className="card">
        <h2>Trang mở chậm (đo ở trình duyệt)</h2>
        <div className="table-wrap"><table>
          <thead><tr><th>Trang</th><th>Lượt mở</th><th>Tổng p50</th><th>Tổng p95</th><th>Chờ dữ liệu p95</th><th>Vì sao</th></tr></thead>
          <tbody>{pages.map((p) => (
            <tr key={p.page}>
              <td><code>{p.page}</code></td><td>{p.views}</td><td>{ms(p.total_p50_ms)}</td>
              <td className={tone(p.total_p95_ms)}>{ms(p.total_p95_ms)}</td><td>{ms(p.data_p95_ms)}</td>
              <td className="muted">{whyPage(p)}</td>
            </tr>))}</tbody>
        </table></div>
        {pages.length === 0 && <p className="muted">Chưa có lượt mở trang nào được đo.</p>}
      </div>

      {agents && (
        <div className="card">
          <h2>Thời gian từng agent trong lượt tư vấn</h2>
          <p className="muted">
            {agents.runs} lượt gần nhất, mỗi lượt p50 {ms(agents.run_p50_ms)}, p95 {ms(agents.run_p95_ms)}; {agents.error_runs} lượt lỗi.
          </p>
          <div className="table-wrap"><table>
            <thead><tr><th>Agent</th><th>Gọi</th><th>Trung bình</th><th>p95</th><th>Tối đa</th><th>Chiếm</th></tr></thead>
            <tbody>{agents.agents.map((a) => (
              <tr key={a.agent}>
                <td>{a.agent}</td><td>{a.calls}</td><td>{ms(a.avg_ms)}</td><td className={tone(a.p95_ms)}>{ms(a.p95_ms)}</td>
                <td>{ms(a.max_ms)}</td>
                <td><span className="bar"><span style={{ width: `${Math.round(a.share * 100)}%` }} /></span> {Math.round(a.share * 100)}%</td>
              </tr>))}</tbody>
          </table></div>
        </div>
      )}

      <div className="card">
        <h2>Tài khoản</h2>
        <div className="table-wrap"><table>
          <thead><tr><th>Email</th><th>Hồ sơ</th><th>Request</th><th>Hoạt động gần nhất</th><th></th></tr></thead>
          <tbody>{users.map((u) => (
            <tr key={u.id}>
              <td>{u.email}</td><td>{u.patients}</td><td>{u.requests}</td><td>{u.last_seen ? when(u.last_seen) : "chưa có"}</td>
              <td><button className="btn-ghost" onClick={() => setUserId(userId === u.id ? undefined : u.id)}>
                {userId === u.id ? "Bỏ lọc" : "Xem hoạt động"}</button></td>
            </tr>))}</tbody>
        </table></div>
      </div>

      <div className="card">
        <h2>Nhật ký truy cập: ai vào hồ sơ của ai</h2>
        <div className="row">
          <label>Hồ sơ số <input inputMode="numeric" value={patientId} onChange={(e) => setPatientId(e.target.value)} style={{ width: 80 }} /></label>
          <label>Đường dẫn chứa <input value={route} onChange={(e) => setRoute(e.target.value)} placeholder="vd /chat" style={{ width: 120 }} /></label>
          <label>Chậm hơn (ms) <input inputMode="numeric" value={minMs} onChange={(e) => setMinMs(e.target.value)} style={{ width: 80 }} /></label>
          <label className="check"><input type="checkbox" checked={errorsOnly} onChange={(e) => setErrorsOnly(e.target.checked)} /> Chỉ lỗi</label>
          {userId && <span className="muted">Đang lọc theo tài khoản số {userId}</span>}
        </div>
        <div className="table-wrap"><table>
          <thead><tr><th>Giờ</th><th>Ai</th><th>Hồ sơ (chủ)</th><th>Request</th><th>Mã</th><th>Byte đầu</th><th>Tổng</th></tr></thead>
          <tbody>{access.map((r) => (
            <tr key={r.id} className={r.status >= 400 ? "row-err" : ""}>
              <td>{when(r.ts)}</td><td>{r.email ?? r.actor ?? "chưa đăng nhập"}</td>
              <td>{r.patient_id ? `#${r.patient_id} (${r.patient_owner ?? "?"})` : "–"}
                {r.patient_id && r.patient_owner && r.email && r.patient_owner !== r.email ? " ⚠ người khác" : ""}</td>
              <td><code>{r.method} {r.route}</code></td><td>{r.status}</td><td>{ms(r.ttfb_ms)}</td>
              <td className={tone(r.ms)}>{ms(r.ms)}</td>
            </tr>))}</tbody>
        </table></div>
        {access.length === 0 && <p className="muted">Không có dòng nào khớp bộ lọc.</p>}
      </div>

      <div className="card">
        <h2>Đăng nhập và đăng ký</h2>
        <div className="table-wrap"><table>
          <thead><tr><th>Giờ</th><th>Email</th><th>Loại</th><th>Kết quả</th><th>Địa chỉ IP</th></tr></thead>
          <tbody>{logins.map((l, i) => (
            <tr key={i} className={l.ok ? "" : "row-err"}>
              <td>{when(l.ts)}</td><td>{l.email ?? "?"}</td><td>{l.route === "/auth/register" ? "đăng ký" : "đăng nhập"}</td>
              <td>{l.ok ? "thành công" : `thất bại (${l.status})`}</td><td>{l.ip ?? "?"}</td>
            </tr>))}</tbody>
        </table></div>
      </div>
    </div>
  );
}
