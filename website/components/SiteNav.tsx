"use client";

import { usePathname } from "next/navigation";

const links = [
  { href: "/", label: "Home" },
  { href: "/documentation/", label: "Documentation" },
  { href: "/contact/", label: "Contact" },
];

export default function SiteNav() {
  const pathname = usePathname();
  return (
    <nav className="sticky top-0 z-50 bg-white/90 backdrop-blur border-b border-black/5">
      <div className="mx-auto max-w-[1120px] px-6 h-16 flex items-center justify-between">
        <a href="/" aria-label="TestRobin — home">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src="/img/logo.png" alt="TestRobin" className="h-10 w-auto" />
        </a>
        <div className="flex items-center gap-7">
          {links.map((l) => (
            <a
              key={l.href}
              href={l.href}
              className={`text-[15px] font-medium transition-colors ${
                pathname === l.href ? "text-[#000055]" : "text-[#555555] hover:text-[#000055]"
              }`}
            >
              {l.label}
            </a>
          ))}
          <a
            href="https://app.testrobin.ai"
            className="text-[15px] font-medium px-4 py-2 rounded-xl border border-black/10 text-[#555555] transition-colors hover:bg-[#e75a1e] hover:border-[#e75a1e] hover:text-white"
          >
            Log in
          </a>
        </div>
      </div>
    </nav>
  );
}
