/**
 * Timestamp formatting and parsing helpers for Workflow Lab timelines.
 */

export function formatMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return '--:--'
  const clamped = Math.max(0, Math.round(ms))
  const totalSeconds = Math.floor(clamped / 1000)
  const hours = Math.floor(totalSeconds / 3600)
  const minutes = Math.floor((totalSeconds % 3600) / 60)
  const seconds = totalSeconds % 60
  const clock = `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`
  return hours > 0 ? `${hours}:${clock}` : clock
}

/**
 * Format milliseconds for editable inputs, preserving sub-second precision
 * (`MM:SS.mmm`) when the timestamp is not an exact whole second.
 */
export function formatMsPrecise(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return '00:00'
  const clamped = Math.max(0, Math.round(ms))
  const base = formatMs(clamped)
  const millis = clamped % 1000
  return millis > 0 ? `${base}.${String(millis).padStart(3, '0')}` : base
}

export function formatSec(sec: number | null | undefined): string {
  if (sec === null || sec === undefined || !Number.isFinite(sec)) return '--:--'
  return formatMs(sec * 1000)
}

/**
 * Parse a user-entered timestamp (`MM:SS`, `HH:MM:SS`, `MM:SS.mmm`, or plain
 * seconds) into integer milliseconds. Returns `null` when invalid.
 */
export function parseTimeToMs(raw: string): number | null {
  const trimmed = raw.trim()
  if (!trimmed) return null
  if (/^\d+(?:\.\d+)?$/.test(trimmed)) {
    const seconds = Number(trimmed)
    return Number.isFinite(seconds) && seconds >= 0 ? Math.round(seconds * 1000) : null
  }
  const parts = trimmed.split(':')
  if (parts.length < 2 || parts.length > 3) return null
  const secondsPart = Number(parts[parts.length - 1])
  const minutesPart = Number(parts[parts.length - 2])
  const hoursPart = parts.length === 3 ? Number(parts[0]) : 0
  if (
    !Number.isFinite(secondsPart) ||
    !Number.isFinite(minutesPart) ||
    !Number.isFinite(hoursPart) ||
    secondsPart < 0 ||
    minutesPart < 0 ||
    hoursPart < 0
  ) {
    return null
  }
  return Math.round((hoursPart * 3600 + minutesPart * 60 + secondsPart) * 1000)
}
