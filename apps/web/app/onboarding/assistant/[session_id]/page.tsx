import type { Metadata } from "next";
import { GuidedStoreSetupWizard } from "@/components/guided-store-setup-wizard";

export const metadata: Metadata = {
  title: "Guided Store Setup",
  description: "Interactive 5 step Guided Store Setup with live Action Log and one tap rollback.",
};

export const dynamic = "force-dynamic";

export default async function GuidedStoreSetupSessionPage({
  params,
}: {
  params: Promise<{ session_id: string }>;
}) {
  const { session_id } = await params;
  return <GuidedStoreSetupWizard sessionId={session_id} />;
}
