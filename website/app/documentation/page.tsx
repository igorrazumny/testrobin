import { pageMetadata } from "@/app/seo";

export const metadata = pageMetadata(
  "/documentation/",
  "Documentation — TestRobin",
  "TestRobin architecture: a vision-only AI agent, plain-English test compilation, and tamper-evident GxP evidence — on AWS.",
);

// Documentation currently serves the architecture reference directly (REQ-593);
// this route exists so /documentation is a stable URL as docs grow beyond it.
export default function Documentation() {
  return (
    <main className="mx-auto max-w-[1120px] px-6 py-16">
      <h1 className="text-[28px] font-bold text-[#000055]">Documentation</h1>
      <p className="mt-4 text-[19px] leading-[1.55] text-[#555555] max-w-[760px]">
        The architecture reference is the heart of the documentation today — the
        high-level picture, the detailed topology, and how the pieces connect.
      </p>
      <p className="mt-6">
        <a
          href="/architecture/"
          className="inline-block px-5 py-3 rounded-xl border border-black/10 text-[19px] text-[#555555] transition-all hover:bg-[#e75a1e] hover:border-[#e75a1e] hover:text-white hover:shadow-lg"
        >
          Open the architecture reference &rarr;
        </a>
      </p>
    </main>
  );
}
