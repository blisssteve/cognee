import { register } from "../instrumentation";

describe("instrumentation register", () => {
  const original = {
    publicUrl: process.env.COGNEE_BACKEND_URL,
    internalUrl: process.env.COGNEE_INTERNAL_BACKEND_URL,
  };

  beforeEach(() => {
    delete process.env.COGNEE_BACKEND_URL;
    delete process.env.COGNEE_INTERNAL_BACKEND_URL;
    jest.spyOn(console, "error").mockImplementation(() => {});
  });
  afterEach(() => {
    if (original.publicUrl === undefined) delete process.env.COGNEE_BACKEND_URL;
    else process.env.COGNEE_BACKEND_URL = original.publicUrl;
    if (original.internalUrl === undefined) delete process.env.COGNEE_INTERNAL_BACKEND_URL;
    else process.env.COGNEE_INTERNAL_BACKEND_URL = original.internalUrl;
    jest.restoreAllMocks();
  });

  it("reports an invalid COGNEE_BACKEND_URL without stopping startup", async () => {
    process.env.COGNEE_BACKEND_URL = "cognee:8000";

    await expect(register()).resolves.toBeUndefined();
    expect(console.error).toHaveBeenCalledWith(
      "[cognee-ui] Invalid backend configuration:",
      expect.objectContaining({ message: expect.stringContaining("COGNEE_BACKEND_URL") }),
    );
  });

  it("reports an invalid COGNEE_INTERNAL_BACKEND_URL without stopping startup", async () => {
    process.env.COGNEE_INTERNAL_BACKEND_URL = "cognee:8000";

    await expect(register()).resolves.toBeUndefined();
    expect(console.error).toHaveBeenCalledWith(
      "[cognee-ui] Invalid backend configuration:",
      expect.objectContaining({ message: expect.stringContaining("COGNEE_INTERNAL_BACKEND_URL") }),
    );
  });

  it("still reports an invalid COGNEE_BACKEND_URL when COGNEE_INTERNAL_BACKEND_URL is valid", async () => {
    process.env.COGNEE_INTERNAL_BACKEND_URL = "http://cognee:8000";
    process.env.COGNEE_BACKEND_URL = "cognee:8000";

    await expect(register()).resolves.toBeUndefined();
    expect(console.error).toHaveBeenCalledWith(
      "[cognee-ui] Invalid backend configuration:",
      expect.objectContaining({ message: expect.stringContaining("COGNEE_BACKEND_URL") }),
    );
  });

  it("stays quiet for valid internal and public URLs", async () => {
    process.env.COGNEE_INTERNAL_BACKEND_URL = "http://cognee:8000";
    process.env.COGNEE_BACKEND_URL = "http://backend.test:8000";

    await register();

    expect(console.error).not.toHaveBeenCalled();
  });
});
