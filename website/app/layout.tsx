import type { Metadata } from "next";
import { Lato } from "next/font/google";
import "./globals.css";

const lato = Lato({ weight: ["300", "400", "700"], subsets: ["latin"] });
import SiteNav from "@/components/SiteNav";

export const metadata: Metadata = {
  metadataBase: new URL("https://testrobin.ai"),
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
      </body>
    </html>
  );
}
