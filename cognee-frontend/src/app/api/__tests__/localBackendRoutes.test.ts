/** @jest-environment node */
import type { NextRequest } from "next/server";
import { GET as visualize } from "../visualize/route";
import { GET as inventory } from "../schema/inventory/route";
import { GET as provenance } from "../schema/provenance/route";
import { GET as legacyProvenance } from "../schema-provenance/route";
import { GET as signout } from "../local-signout/route";
import { GET as runtimeConfig } from "../runtime-config/route";

// jest-fetch-mock replaces global Response with node-fetch's class, which omits
// the static Response.json() helper present in Node's native Web Fetch API.
if (typeof Response.json !== "function") {
  Response.json = (value: unknown, init?: ResponseInit) =>
    new Response(JSON.stringify(value), init);
}
jest.mock("next/server", () => ({
  NextResponse: class extends Response {
    cookies = { set: jest.fn() };
    static json(value: unknown, init?: ResponseInit) {
      return new Response(JSON.stringify(value), init);
    }
    static redirect(url: URL) {
      return new this(null, { status: 307, headers: { location: url.toString() } });
    }
  },
}));

const routes = [visualize, inventory, provenance, legacyProvenance];
const originalEnv = { ...process.env };
function request(headers: Record<string, string> = {}): NextRequest {
  return Object.assign(new Request("http://ui.test/api/test?dataset_id=demo", { headers }), {
    nextUrl: new URL("http://ui.test/api/test?dataset_id=demo"),
  }) as NextRequest;
}

beforeEach(() => {
  fetchMock.resetMocks();
  delete process.env.COGNEE_INTERNAL_BACKEND_URL;
  process.env.COGNEE_BACKEND_URL = "http://configured.test:9100/";
  jest.spyOn(console, "log").mockImplementation(() => {});
  jest.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  process.env = { ...originalEnv };
  jest.restoreAllMocks();
});

it.each(routes)("sends an anonymous request on as-is, without logging in (%#)", async (route) => {
  fetchMock.mockResponseOnce("", { status: 401 });
  const response = await route(request());
  expect(response.status).toBe(401);
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(fetchMock.mock.calls[0][0]).toMatch(/^http:\/\/configured.test:9100\/api\/v1\//);
  expect(fetchMock.mock.calls[0][1]?.headers).toEqual({});
});

it.each(routes.flatMap(route => ["cookie", "authorization", "x-api-key"].map(header => ({ route, header }))))(
  "forwards $header", async ({ route, header }) => {
    fetchMock.mockResponseOnce("{}");
    await route(request({ [header]: "user-credential" }));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][1]?.headers).toEqual({ [header]: "user-credential" });
    expect(fetchMock.mock.calls[0][0]).toMatch(/^http:\/\/configured.test:9100\/api\/v1\//);
  },
);

it("logs out against the runtime backend", async () => {
  fetchMock.mockResponseOnce("");
  const response = await signout(request({ cookie: "session=test" }));
  expect(fetchMock).toHaveBeenCalledWith("http://configured.test:9100/api/v1/auth/logout", {
    method: "POST", headers: { cookie: "session=test" },
  });
  expect(response.status).toBe(307);
  expect(response.headers.get("location")).toBe("http://ui.test/local-login");
});

describe("when both COGNEE_INTERNAL_BACKEND_URL and COGNEE_BACKEND_URL are set", () => {
  beforeEach(() => {
    process.env.COGNEE_INTERNAL_BACKEND_URL = "http://internal.cognee:8000/";
    process.env.COGNEE_BACKEND_URL = "https://public.cognee.test/";
  });

  it.each(routes)("forwards server route requests to COGNEE_INTERNAL_BACKEND_URL (%#)", async (route) => {
    fetchMock.mockResponseOnce("{}");
    await route(request({ authorization: "Bearer test-token" }));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toMatch(/^http:\/\/internal\.cognee:8000\/api\/v1\//);
    expect(fetchMock.mock.calls[0][0]).not.toContain("public.cognee.test");
  });

  it("logs out against COGNEE_INTERNAL_BACKEND_URL while redirecting on the UI origin", async () => {
    fetchMock.mockResponseOnce("");
    const response = await signout(request({ cookie: "session=test" }));
    expect(fetchMock).toHaveBeenCalledWith("http://internal.cognee:8000/api/v1/auth/logout", {
      method: "POST", headers: { cookie: "session=test" },
    });
    expect(response.headers.get("location")).toBe("http://ui.test/local-login");
  });

  it("publishes only COGNEE_BACKEND_URL from /api/runtime-config without leaking internal URL", async () => {
    const bothSetBody = await runtimeConfig().text();
    expect(JSON.parse(bothSetBody)).toEqual({ backendUrl: "https://public.cognee.test" });
    expect(bothSetBody).not.toContain("internal.cognee");

    delete process.env.COGNEE_BACKEND_URL;
    const internalOnlyBody = await runtimeConfig().text();
    expect(JSON.parse(internalOnlyBody)).toEqual({ backendUrl: null });
    expect(internalOnlyBody).not.toContain("internal.cognee");
  });
});
