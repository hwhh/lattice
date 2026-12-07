import type { Metadata } from "next";
import { Inter } from "next/font/google";
import { WorkspaceFrame } from "@/components/workspace/frame";
import { Providers } from "@/components/providers";
import "./globals.css";

const inter = Inter({ variable: "--font-sans", subsets: ["latin"] });

export const metadata: Metadata = {
  title: "Lattice",
  description: "A workspace for coding asks, agent runs, decisions, and verified results.",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en" suppressHydrationWarning className={`${inter.variable} h-full antialiased`}>
      <body className="min-h-full">
        <Providers>
          <WorkspaceFrame>{children}</WorkspaceFrame>
        </Providers>
      </body>
    </html>
  );
}
