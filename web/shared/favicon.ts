// 浏览器标签页图标：与产品 logo 同源，避免「网页有标、标签没有」。
import { AURIX_LOGO_URL } from "./logo";

export function installFavicon(): void {
  const link = document.createElement("link");
  link.rel = "icon";
  link.type = "image/svg+xml";
  link.href = AURIX_LOGO_URL;
  document.head.appendChild(link);
}
