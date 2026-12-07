// Use the decimal spelling sent over JSON, just as the ledger uses Decimal(str(value)).
export function decimalRatio(value: number): [bigint, bigint] {
  const [mantissa, exponent = "0"] = String(value).split("e")
  const [whole, fraction = ""] = mantissa.split(".")
  const digits = BigInt(whole + fraction)
  const places = fraction.length - Number(exponent)
  return places < 0 ? [digits * 10n ** BigInt(-places), 1n] : [digits, 10n ** BigInt(places)]
}
