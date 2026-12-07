import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  /* config options here */
  // `pnpm build` writes out/, which `python -m lattice.api --ui-dir` serves.
  output: "export",
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
