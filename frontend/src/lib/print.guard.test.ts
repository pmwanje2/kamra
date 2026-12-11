import ts from "typescript"
import { describe, expect, it } from "vitest"
import indexCss from "../index.css?raw"

const sourceFiles = import.meta.glob<string>("../**/*.{ts,tsx}", {
  query: "?raw",
  import: "default",
  eager: true,
})

function stripCssComments(css: string): string {
  return css.replace(/\/\*[\s\S]*?\*\//g, "")
}

function extractAtPageBlocks(css: string): string[] {
  const clean = stripCssComments(css)
  const blocks: string[] = []
  const re = /@page\b[^{]*\{/gi
  let match: RegExpExecArray | null
  while ((match = re.exec(clean)) !== null) {
    let depth = 1
    let idx = match.index + match[0].length
    while (idx < clean.length && depth > 0) {
      if (clean[idx] === "{") depth++
      else if (clean[idx] === "}") depth--
      idx++
    }
    blocks.push(clean.slice(match.index, idx))
  }
  return blocks
}

function productionSources(): Array<[string, string]> {
  return Object.entries(sourceFiles)
    .map(([key, text]): [string, string] => [
      key.startsWith("./") ? `lib/${key.slice(2)}` : key.replace(/^\.\.\//, ""),
      text,
    ])
    .filter(([rel]) => !/\.test\.(ts|tsx)$/.test(rel) && !rel.endsWith(".d.ts"))
    .sort(([a], [b]) => a.localeCompare(b))
}

describe("K-PRINT-1 print hygiene guards", () => {
  it("declares zero @page size descriptors and no named audit/wide pages in index.css", () => {
    const pageBlocks = extractAtPageBlocks(indexCss)
    expect(pageBlocks.length).toBeGreaterThan(0)
    const sizeOffenders = pageBlocks.filter((block) => /\bsize\s*:/i.test(block))
    expect(sizeOffenders, "no @page block in index.css may declare size:").toEqual([])
    const namedOffenders = pageBlocks.filter((block) => /^@page\s+(?:audit|wide)\b/i.test(block))
    expect(namedOffenders, "named @page audit/wide rules must be deleted").toEqual([])
  })

  it("allows window.print() only in src/lib/print.ts", () => {
    const offenders: string[] = []
    for (const [rel, text] of productionSources()) {
      if (rel === "lib/print.ts") continue
      if (!text.includes("print")) continue
      const sf = ts.createSourceFile(rel, text, ts.ScriptTarget.Latest, true)
      const visit = (node: ts.Node) => {
        if (
          ts.isCallExpression(node) &&
          ts.isPropertyAccessExpression(node.expression) &&
          ts.isIdentifier(node.expression.expression) &&
          node.expression.expression.text === "window" &&
          node.expression.name.text === "print"
        ) {
          const { line } = sf.getLineAndCharacterOfPosition(node.getStart())
          offenders.push(`${rel}:${line + 1}`)
        }
        ts.forEachChild(node, visit)
      }
      visit(sf)
    }
    expect(offenders, "all window.print() calls must go through src/lib/print.ts").toEqual([])
  })

  it("has no inline @page A4 size locks or named audit/wide page styles in screens or components", () => {
    const offenders: string[] = []
    for (const [rel, text] of productionSources()) {
      if (rel === "lib/print.ts" || rel === "lib/thermal.ts") continue
      if (!text.includes("@page")) continue
      const sf = ts.createSourceFile(rel, text, ts.ScriptTarget.Latest, true)
      const visit = (node: ts.Node) => {
        if (ts.isStringLiteralLike(node) || ts.isTemplateLiteralToken(node)) {
          const val = node.text
          if (/@page\b[^}]*\bsize\s*:(?!\s*auto(?:\s*[;}]))/i.test(val) || /@page\s+(?:audit|wide)\b/i.test(val)) {
            const { line } = sf.getLineAndCharacterOfPosition(node.getStart())
            offenders.push(`${rel}:${line + 1}: ${val.trim()}`)
          }
        }
        ts.forEachChild(node, visit)
      }
      visit(sf)
    }
    expect(offenders, "inline @page rules must never lock A4 size or use named audit/wide pages").toEqual([])
  })
})
