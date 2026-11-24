import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { installFavicon } from "@shared/favicon";
import "./styles.css";
import { App } from "./App";
import { CALLBACK_PATH } from "./connect";
import { ConnectCallback } from "./ConnectCallback";

installFavicon();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    {location.pathname === CALLBACK_PATH ? <ConnectCallback /> : <App />}
  </StrictMode>,
);
