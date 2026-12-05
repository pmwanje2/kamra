// @vitest-environment jsdom
import { renderToStaticMarkup } from "react-dom/server"
import { expect, it } from "vitest"
import { newStay } from "../../lib/quickReservation"
import StayBar from "./StayBar"

it.each([[1, "1 night"], [2, "2 nights"]] as const)("labels a %i-night stay", (nights, label) => {
  const stay = newStay({ date: "2026-12-05", nights })
  const html = renderToStaticMarkup(<StayBar stay={stay} options={null} change={() => {}} resize={() => {}} />)
  expect(html).toContain(`<span>${label}</span>`)
})
