import {
  availabilityCheckedOn,
  availabilityDetail,
  availabilityLabel,
  availabilityState,
  availabilityTone,
  type AvailabilityReading,
} from "@/lib/availability";

/**
 * The admissions-availability block (Campaign 77).
 *
 * It is kept visually and semantically separate from every eligibility card on the site. A student
 * reads "Recruitment temporarily paused" as a statement about the *route*, while "Eligibility" cards
 * talk about the *application's merits*. When there is no reading at all the block is not rendered -
 * absence of evidence is not rendered as UNKNOWN noise on a page that has nothing to say.
 */
export function AvailabilityCard({
  reading,
  institutionName,
  compact = false,
}: {
  reading: AvailabilityReading | null | undefined;
  institutionName?: string;
  compact?: boolean;
}) {
  if (!reading) return null;
  const state = availabilityState(reading);
  const checked = availabilityCheckedOn(reading);
  const source = reading.evidence?.source_url ?? null;
  const detail = availabilityDetail(reading);

  return (
    <section
      aria-label="Admissions availability"
      className={`rounded-xl ring-1 ${availabilityTone(state)} ${compact ? "p-3" : "p-4"}`}
    >
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-[13px] font-bold uppercase tracking-wide">
          {institutionName ? `${institutionName} — admissions availability` : "Admissions availability"}
        </h3>
        <span className="rounded-full bg-white/70 px-2 py-0.5 text-[11px] font-bold ring-1 ring-inset ring-black/5">
          {availabilityLabel(reading)}
        </span>
      </div>
      <p className={`mt-2 leading-relaxed ${compact ? "text-[11px]" : "text-[12px]"}`}>{detail}</p>
      <p className="mt-2 text-[11px] opacity-80">
        Availability is a separate fact from academic eligibility. A paused or closed route is never a
        rejection, and an open route is never an offer.
      </p>
      {(checked || source) && (
        <p className="mt-1 text-[11px] opacity-80">
          {checked ? `Status checked ${checked}` : "Status checked recently"}
          {source && (
            <>
              {" · "}
              <a
                href={source}
                target="_blank"
                rel="noopener noreferrer nofollow"
                className="underline underline-offset-2"
              >
                the institution&apos;s own statement
              </a>
            </>
          )}
        </p>
      )}
    </section>
  );
}
