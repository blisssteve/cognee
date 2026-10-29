import CogneeUser from "./CogneeUser";
import getLocalApiUrl from "@/utils/getLocalApiUrl";

const localApiUrl = process.env.NEXT_PUBLIC_LOCAL_API_URL || "http://localhost:8000";

export default async function getLocalUser(): Promise<CogneeUser | null> {
  const localApiUrl = getLocalApiUrl();
  try {
    const response = await global.fetch(`${localApiUrl}/api/v1/users/me`, {
      credentials: "include",
    });

    if (!response.ok) {
      return null;
    }

    const user = await response.json();
    const email = user.email || "local@cognee.local";

    return {
      id: user.id || "local",
      name: user.name || user.full_name || email.split("@")[0],
      email,
      picture: user.picture || user.image || "",
    };
  } catch {
    return null;
  }
}
