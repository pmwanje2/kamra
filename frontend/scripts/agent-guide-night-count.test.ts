// @vitest-environment jsdom
import { expect, it, vi } from "vitest"
import { flows } from "../src/components/AgentGuide"
import type { Snapshot } from "../src/lib/api"

it.each([[1, "1 night"], [2, "2 nights"]] as const)("labels a %i-night arrival", async (nights, label) => {
  const snapshot = { rooms: [], arrivals: [{ name: "RES-1", guest_name: "Ada", nights }] } as Snapshot
  const result = await flows().checkin.steps[0].load({}, {
    snapshot: async () => snapshot, options: vi.fn(), outlets: vi.fn(), menu: vi.fn(),
  })
  expect(result.choices[0].hint?.split(" · ")).toContain(label)
})

it.each([[1, "1 night"], [2, "2 nights"]] as const)("summarizes a %i-night booking", (nights, label) => {
  const answer = (value: string) => ({ value, label: value })
  const result = flows().booking.finish({
    guest: answer("Ada"), adults: answer("2"), nights: answer(String(nights)),
    room_type: answer("Standard"), date: answer("2026-12-05"),
  }, false)
  expect(result).toMatchObject({ say: expect.stringContaining(` · ${label} · `) })
})
