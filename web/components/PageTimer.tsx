"use client";

import { usePathname } from "next/navigation";
import { useEffect, useRef } from "react";
import { api } from "@/lib/api";
import { measurePage } from "@/lib/telemetry";

/** Đo mỗi lần mở trang và báo về máy chủ để trang quản trị chỉ ra trang nào chậm và vì sao. Không hiện gì ra giao diện. */
export function PageTimer({ patientId }: { patientId: number }) {
  const pathname = usePathname();
  const first = useRef(true);
  useEffect(() => {
    if (pathname.startsWith("/admin")) return; // không đo chính trang quản trị
    const isFirst = first.current;
    first.current = false;
    return measurePage(pathname, isFirst, (r) => {
      api.reportPage({ ...r, patient_id: patientId }).catch(() => {
        /* đo lường lỗi không được làm phiền người dùng */
      });
    });
  }, [pathname, patientId]);
  return null;
}
