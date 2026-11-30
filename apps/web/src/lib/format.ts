/** Montos iguales en toda la app: «USD 6.900» (código de moneda, punto de miles, sin decimales
 * salvo que los tenga). Antes cada pantalla los mostraba distinto («6900 US$», «USD 34.035»). */
export function amount(value: number, currency = "USD"): string {
  const decimals = Math.round(value * 100) % 100 !== 0 ? 2 : 0;
  const [int, dec] = Math.abs(value).toFixed(decimals).split(".");
  const grouped = int.replace(/\B(?=(\d{3})+(?!\d))/g, ".");
  return `${value < 0 ? "−" : ""}${currency} ${grouped}${dec ? `,${dec}` : ""}`;
}

/** Uno o varios montos por moneda: «USD 6.900 · COP 2.000.000». */
export function money(values: Record<string, number> | number, currency = "USD", empty = "USD 0"): string {
  const entries = typeof values === "number" ? [[currency, values] as const] : Object.entries(values);
  if (!entries.length) return empty;
  return entries.map(([cur, v]) => amount(v, cur)).join(" · ");
}
