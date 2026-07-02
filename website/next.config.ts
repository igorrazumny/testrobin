import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Per-route static HTML at build time — deployed as plain files to Amplify
  // Hosting (REQ-592). No server runtime anywhere in the website target.
  output: "export",
  trailingSlash: false,
};

export default nextConfig;
