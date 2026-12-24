import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Counterpoint",
  description: "Five perspectives. One verdict.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body className="min-h-screen bg-paper font-sans text-ink">
        <div className="mx-auto max-w-content px-6 md:px-12">{children}</div>
      </body>
    </html>
  );
}
