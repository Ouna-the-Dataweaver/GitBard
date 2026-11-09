import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  base: "/admin/",
  plugins: [react()],
  server: {
    host: "0.0.0.0",
    port: 5173,
    proxy: {
      "/api/reviews": {
        target: "http://localhost:8585",
        changeOrigin: true,
      },
      "/api/admin": {
        target: "http://localhost:8585",
        changeOrigin: true,
      },
    },
  },
});
