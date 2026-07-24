const configuredLocalApiUrl =
  process.env.NEXT_PUBLIC_LOCAL_API_URL || "http://localhost:8000";

/**
 * Return an API URL that is same-site with the browser when the UI is opened
 * locally. This keeps Cognee's HttpOnly auth cookie first-party instead of
 * sending a localhost login to the separately hosted TSDProxy API origin.
 *
 * Tailnet-hosted UI sessions continue to use NEXT_PUBLIC_LOCAL_API_URL.
 */
export default function getLocalApiUrl(): string {
  if (typeof window !== "undefined") {
    const { hostname, protocol } = window.location;
    if (hostname === "localhost" || hostname === "127.0.0.1" || hostname === "::1" || hostname === "[::1]") {
      const formattedHost = hostname.includes(":") && !hostname.startsWith("[")
        ? `[${hostname}]`
        : hostname;
      return `${protocol}//${formattedHost}:8000`;
    }
  }

  return configuredLocalApiUrl;
}
