import type { Metadata } from "next";
import localFont from "next/font/local";
import "./globals.css";
import "./site.css";

const lato = localFont({
  display: "swap",
  src: [
    { path: "./fonts/lato-300.woff2", weight: "300", style: "normal" },
    { path: "./fonts/lato-400.woff2", weight: "400", style: "normal" },
    { path: "./fonts/lato-700.woff2", weight: "700", style: "normal" },
  ],
});
import SiteNav from "@/components/SiteNav";
import SiteFooter from "@/components/SiteFooter";

export const metadata: Metadata = {
  metadataBase: new URL("https://testrobin.ai"),
  // The TestRobin mark in the browser tab (REQ-593), the same file the architecture page uses.
  icons: { icon: "/assets/icon-32.png" },
  title: "TestRobin — AI test execution with GxP evidence",
  description:
    "Write a test in plain English. An autonomous AI agent drives a real browser by sight — no selectors — and produces a tamper-evident, step-by-step GxP evidence report.",
  openGraph: {
    title: "TestRobin — AI test execution with GxP evidence",
    description:
      "Plain-English tests, executed by a vision-only AI agent in a real browser, with a qualified evidence report at the end.",
    url: "https://testrobin.ai",
    siteName: "TestRobin",
    type: "website",
  },
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body className={lato.className}>
        <SiteNav />
        {children}
        <SiteFooter />
      </body>
    </html>
  );
}
