// Mirrors the backend's EmailCategory / PriorityLevel enums (app/models/enums.py).
export const CATEGORY_CHOICES = [
  { value: 'important', label: 'Important' },
  { value: 'requires_action', label: 'Requires Action' },
  { value: 'informational', label: 'Informational' },
  { value: 'promotional', label: 'Promotional' },
  { value: 'potentially_suspicious', label: 'Potentially Suspicious' },
]

export const PRIORITY_CHOICES = [
  { value: 'high', label: 'High' },
  { value: 'medium', label: 'Medium' },
  { value: 'low', label: 'Low' },
]

// The AI returns a raw 0-1 self-reported score, not a calibrated statistical
// probability — presenting it as "87% confident" would overclaim precision
// it doesn't have. We bucket it into a plain label instead, and the exact
// number is only ever shown as supplementary detail (e.g. a tooltip).
export function confidenceLabel(score) {
  if (score === null || score === undefined) return null
  if (score >= 0.75) return 'High confidence'
  if (score >= 0.45) return 'Medium confidence'
  return 'Low confidence'
}

// Mirrors the backend's provider names (app/api/deps.py's AI_PRIMARY_PROVIDER
// / AI_FALLBACK_PROVIDER values) for display next to "Analyzed" — kept
// subtle, e.g. "Anthropic" or "OpenAI (fallback)".
const PROVIDER_LABELS = {
  anthropic: 'Anthropic',
  openai: 'OpenAI',
  gemini: 'Gemini',
}

export function providerLabel(providerName) {
  return PROVIDER_LABELS[providerName] ?? providerName
}
