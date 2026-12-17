// What the methods share with the rest of selftrials: one day's value, a method card, and the order sources are read in.
// In selftrials' own app these sit beside its database code; here they stand alone so the methods need nothing else.

/** One value a day from one source: the shape every method reads. `date` is the local day, YYYY-MM-DD. */
export type Point = { date: string; value: number; source: string };

export type Source = { title: string; year: number; url: string };

/** A method card: plain words first (lead, body), the detail for experts under it, then its sources and code. */
export type MethodCard = { id: string; name: string; lead: string; body: string; what: string; assumes: string; sources: Source[]; code: string[] };

/** A person's own order of vendors for some types, first preferred: type → vendors. */
export type SourceOrder = Record<string, string[]>;

/** The default order of vendors when a type has more than one source: `sources` in schema/types.yaml. */
export const SOURCE_PRIORITY: readonly string[] = [
  "oura", "whoop", "garmin", "polar", "fitbit", "apple", "withings", "dexcom", "nightscout", "libre", "lingo", "bodyspec", "inbody", "omron",
  "openscale", "cronometer", "macrofactor", "hevy", "peloton", "activity_files", "manual",
];

/** A stream named per app (`apple.watch`) belongs to its vendor. */
export const vendorOf = (source: string) => source.split(".")[0];

/** Lower wins: the person's vendors for this type in their order, then the rest by the default order, an unlisted
 *  vendor last. py/client/bodydata/to/_sources.py ranks the same way. */
export function sourceRank(source: string, type?: string, order?: SourceOrder | null): number {
  const listed = (type && order?.[type]) || [];
  const v = vendorOf(source);
  const i = listed.indexOf(v);
  if (i >= 0) return i;
  const base = SOURCE_PRIORITY.indexOf(v);
  return listed.length + (base < 0 ? SOURCE_PRIORITY.length : base);
}
