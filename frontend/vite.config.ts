import tailwindcss from "@tailwindcss/vite";
import { defineConfig } from "vite";
const proxy = { "/api": process.env.BACKEND_URL || "http://127.0.0.1:8080" };
export default defineConfig({ plugins: [tailwindcss()], server: { proxy }, preview: { proxy } });
