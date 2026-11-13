const mockTrackEvent = jest.fn();
jest.mock("@/modules/analytics", () => ({
  trackEvent: (...args: unknown[]) => mockTrackEvent(...args),
}));

const mockUseTenant = jest.fn();
jest.mock("@/modules/tenant/TenantProvider", () => ({
  useTenant: () => mockUseTenant(),
}));

import type { ComponentProps } from "react";
import { renderHook } from "@testing-library/react";
import type { AgentConnectionStatus } from "@/ui/elements/AgentConnectionStatus";
import { useOnboardingTrackEvent } from "../useOnboardingTrackEvent";

beforeEach(() => {
  jest.clearAllMocks();
  mockUseTenant.mockReturnValue({ tenant: { tenant_id: "tenant-123" } });
});

describe("useOnboardingTrackEvent", () => {
  it("stamps active tenant_id onto events with or without additionalProperties", () => {
    const { result } = renderHook(() => useOnboardingTrackEvent());

    result.current({ pageName: "Onboarding", eventName: "onboarding_skipped" });
    result.current({
      pageName: "Onboarding",
      eventName: "onboarding_completed",
      additionalProperties: { destination: "dashboard", path: "claude-code" },
    });

    expect(mockTrackEvent).toHaveBeenNthCalledWith(1, {
      pageName: "Onboarding",
      eventName: "onboarding_skipped",
      additionalProperties: { tenant_id: "tenant-123" },
    });
    expect(mockTrackEvent).toHaveBeenNthCalledWith(2, {
      pageName: "Onboarding",
      eventName: "onboarding_completed",
      additionalProperties: {
        tenant_id: "tenant-123",
        destination: "dashboard",
        path: "claude-code",
      },
    });
  });

  it("allows caller additionalProperties.tenant_id to override context tenant_id", () => {
    const { result } = renderHook(() => useOnboardingTrackEvent());

    result.current({
      pageName: "Onboarding",
      eventName: "onboarding_step_completed",
      additionalProperties: { tenant_id: "override-tenant", step: "2" },
    });

    expect(mockTrackEvent).toHaveBeenCalledWith({
      pageName: "Onboarding",
      eventName: "onboarding_step_completed",
      additionalProperties: { tenant_id: "override-tenant", step: "2" },
    });
  });

  it("omits tenant_id when tenant is absent or tenant_id is empty", () => {
    mockUseTenant.mockReturnValue({ tenant: null });
    const { result, rerender } = renderHook(() => useOnboardingTrackEvent());

    result.current({
      pageName: "Onboarding",
      eventName: "provisioning_started",
      additionalProperties: { step: "0" },
    });

    mockUseTenant.mockReturnValue({ tenant: { tenant_id: "" } });
    rerender();

    result.current({ pageName: "Onboarding", eventName: "onboarding_skipped" });

    expect(mockTrackEvent).toHaveBeenNthCalledWith(1, {
      pageName: "Onboarding",
      eventName: "provisioning_started",
      additionalProperties: { step: "0" },
    });
    expect(mockTrackEvent.mock.calls[0][0].additionalProperties).not.toHaveProperty("tenant_id");

    expect(mockTrackEvent).toHaveBeenNthCalledWith(2, {
      pageName: "Onboarding",
      eventName: "onboarding_skipped",
      additionalProperties: {},
    });
    expect(mockTrackEvent.mock.calls[1][0].additionalProperties).not.toHaveProperty("tenant_id");
  });

  it("reflects live tenant changes across rerenders without stale caching", () => {
    mockUseTenant.mockReturnValue({ tenant: null });
    const { result, rerender } = renderHook(() => useOnboardingTrackEvent());

    result.current({ pageName: "Onboarding", eventName: "provisioning_started" });

    mockUseTenant.mockReturnValue({ tenant: { tenant_id: "tenant-next" } });
    rerender();

    result.current({ pageName: "Onboarding", eventName: "provisioning_completed" });

    expect(mockTrackEvent).toHaveBeenNthCalledWith(1, {
      pageName: "Onboarding",
      eventName: "provisioning_started",
      additionalProperties: {},
    });
    expect(mockTrackEvent).toHaveBeenNthCalledWith(2, {
      pageName: "Onboarding",
      eventName: "provisioning_completed",
      additionalProperties: { tenant_id: "tenant-next" },
    });
  });

  it("passes through optional fields, unknown additionalProperties values, and extra top-level properties", () => {
    const { result } = renderHook(() => useOnboardingTrackEvent());

    result.current({});
    result.current({ eventName: "event_only" });
    result.current({ pageName: "Onboarding" });
    result.current({
      pageName: "Onboarding",
      eventName: "custom_saas_event",
      category: "setup",
      attemptCount: 2,
      additionalProperties: {
        fileCount: 3,
        skipped: false,
        tags: ["pdf", "md"],
        nested: { ok: true },
      },
    });

    expect(mockTrackEvent).toHaveBeenNthCalledWith(1, {
      additionalProperties: { tenant_id: "tenant-123" },
    });
    expect(mockTrackEvent).toHaveBeenNthCalledWith(2, {
      eventName: "event_only",
      additionalProperties: { tenant_id: "tenant-123" },
    });
    expect(mockTrackEvent).toHaveBeenNthCalledWith(3, {
      pageName: "Onboarding",
      additionalProperties: { tenant_id: "tenant-123" },
    });
    expect(mockTrackEvent).toHaveBeenNthCalledWith(4, {
      pageName: "Onboarding",
      eventName: "custom_saas_event",
      category: "setup",
      attemptCount: 2,
      additionalProperties: {
        tenant_id: "tenant-123",
        fileCount: 3,
        skipped: false,
        tags: ["pdf", "md"],
        nested: { ok: true },
      },
    });
  });

  it("is assignable to AgentConnectionStatus track callback and enriches its events", () => {
    const { result } = renderHook(() => useOnboardingTrackEvent());
    const statusTrack: NonNullable<ComponentProps<typeof AgentConnectionStatus>["track"]> = result.current;

    statusTrack({
      pageName: "Onboarding",
      eventName: "agent_connected",
      additionalProperties: { agent: "claude-code", signal: "registration" },
    });

    expect(mockTrackEvent).toHaveBeenCalledWith({
      pageName: "Onboarding",
      eventName: "agent_connected",
      additionalProperties: {
        tenant_id: "tenant-123",
        agent: "claude-code",
        signal: "registration",
      },
    });
  });
});
