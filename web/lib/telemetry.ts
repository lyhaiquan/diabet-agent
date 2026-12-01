// Đo thời gian mở trang ở trình duyệt, gửi về /telemetry/page cho trang quản trị.
// Chỉ gửi tên trang, số mili giây và đường dẫn API đã đổi số id thành :id. Không gửi nội dung, số đo hay tên hồ sơ.

type Call = { path: string; ms: number; end: number };

const calls: Call[] = [];
let inflight = 0;
let lastEnd = 0;

/** Đổi /patients/12/summary thành /patients/:id/summary, bỏ phần ?query. */
export function normalizePath(path: string): string {
  return path.split("?")[0].replace(/\/\d+/g, "/:id");
}

/** api.ts gọi hàm này quanh mỗi lần fetch. */
export function trackStart(): () => void {
  const t0 = performance.now();
  inflight += 1;
  return () => {
    inflight -= 1;
    lastEnd = performance.now();
  };
}
export function trackCall(path: string, ms: number) {
  if (path.startsWith("/telemetry")) return;
  calls.push({ path: normalizePath(path), ms, end: performance.now() });
  if (calls.length > 200) calls.shift();
}

export type PageReport = {
  page: string;
  nav_ms: number | null;
  data_ms: number | null;
  total_ms: number;
  api_calls: number;
  slowest_api: string | null;
  slowest_ms: number | null;
};

/**
 * Bắt đầu đo một lần mở trang. Khi không còn request nào đang chạy trong 300 ms (hoặc quá 15 giây) thì chốt số đo:
 * - total_ms: từ lúc chuyển trang tới lúc dữ liệu đã về và giao diện yên;
 * - data_ms: từ lúc chuyển trang tới lần phản hồi API cuối cùng;
 * - nav_ms: chỉ có ở lần tải đầu tiên của tab (thời gian trình duyệt tải trang), các lần chuyển sau là null.
 */
export function measurePage(page: string, first: boolean, done: (r: PageReport) => void): () => void {
  const t0 = performance.now();
  const startIndex = calls.length;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let cancelled = false;

  const finish = () => {
    const mine = calls.slice(startIndex);
    const slow = mine.reduce<Call | null>((a, c) => (a === null || c.ms > a.ms ? c : a), null);
    const lastData = mine.reduce((a, c) => Math.max(a, c.end), 0);
    let nav: number | null = null;
    if (first) {
      const entry = performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined;
      if (entry) nav = Math.round(entry.domContentLoadedEventEnd);
    }
    done({
      page,
      nav_ms: nav,
      data_ms: mine.length ? Math.round(lastData - t0) : null,
      total_ms: Math.round(performance.now() - t0),
      api_calls: mine.length,
      slowest_api: slow ? slow.path : null,
      slowest_ms: slow ? Math.round(slow.ms) : null,
    });
  };

  const poll = () => {
    if (cancelled) return;
    const quiet = inflight === 0 && performance.now() - Math.max(lastEnd, t0) >= 300;
    if (quiet || performance.now() - t0 > 15000) finish();
    else timer = setTimeout(poll, 100);
  };
  timer = setTimeout(poll, 150);
  return () => {
    cancelled = true;
    if (timer) clearTimeout(timer);
  };
}
