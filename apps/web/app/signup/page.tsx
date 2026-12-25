import { redirect } from "next/navigation";

/** Visitors who guess /signup land on merchant onboarding instead of a 404. */
export default function SignupRedirectPage(): never {
  redirect("/onboarding");
}
