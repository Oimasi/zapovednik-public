import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App.tsx";
import "./styles.css";
import { installNeigh } from "./lib/neigh.ts";

installNeigh();

const root = document.getElementById("root");
if (!root) throw new Error("Нет элемента #root в index.html");

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
