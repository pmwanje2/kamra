// @vitest-environment node
import { fileURLToPath } from "node:url"
import { build } from "vite"
import { expect, it } from "vitest"

const frontendRoot = fileURLToPath(new URL("../", import.meta.url))
const DEMO_CRED_PATTERNS = [
  /Kamra(?:Admin|GM|Desk|Rev|Fin|HK)1!/,
  /(?:admin|gm|frontdesk|revenue|finance|hk)@kamra\.local/i,
]

it("strips all hardcoded demo credentials from the production Vite bundle", async () => {
  const result = await build({
    root: frontendRoot,
    mode: "production",
    logLevel: "silent",
    build: { write: false },
  })
  const outputs = Array.isArray(result) ? result : [result]
  const chunks = outputs.flatMap(entry =>
    "output" in entry
      ? entry.output.filter((item): item is Extract<typeof item, { type: "chunk" }> => item.type === "chunk")
      : [],
  )
  const loginChunk = chunks.find(c => c.fileName.includes("Login") || c.facadeModuleId?.endsWith("/screens/Login.tsx"))
  expect(loginChunk, "expected a compiled Login chunk in production bundle").toBeDefined()

  const leaks: string[] = []
  for (const chunk of chunks) {
    for (const pattern of DEMO_CRED_PATTERNS) {
      const match = chunk.code.match(pattern)
      if (match) leaks.push(`${chunk.fileName}: ${match[0]}`)
    }
  }
  expect(leaks).toEqual([])
}, 60_000)
