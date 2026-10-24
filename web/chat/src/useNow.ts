import { useEffect, useState } from "react";

/** 每 interval 毫秒刷新一次的当前时刻（只用于显示倒计时、走时）。 */
export function useNow(interval = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), interval);
    return () => clearInterval(t);
  }, [interval]);
  return now;
}
