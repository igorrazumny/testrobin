import ContactForm from "@/components/ContactForm";
import { pageMetadata } from "@/app/seo";

export const metadata = pageMetadata(
  "/contact/",
  "Contact — TestRobin",
  "Get in touch with the TestRobin team.",
);

export default function Contact() {
  return (
    <main className="mx-auto max-w-[1120px] px-6 py-16">
      <h1 className="text-[28px] font-bold text-[#000055]">Contact</h1>
      <p className="mt-4 mb-8 text-[19px] leading-[1.55] text-[#555555] max-w-[560px]">
        Questions about TestRobin? Send us a message and we&rsquo;ll get back to you.
      </p>
      <ContactForm />
    </main>
  );
}
