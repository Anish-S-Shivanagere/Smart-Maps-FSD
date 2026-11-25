import React from "react";
import { createRoot } from "react-dom/client";
import { setWorkerUrl } from "maplibre-gl";
import mapWorkerUrl from "maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url";
import "maplibre-gl/dist/maplibre-gl.css";
import "./style.css";
import App from "./App.jsx";
import AdminPage from "./AdminPage.jsx";

setWorkerUrl(mapWorkerUrl);

const Page = window.location.pathname.replace(/\/$/, "") === "/admin" ? AdminPage : App;
createRoot(document.getElementById("root")).render(<Page />);
