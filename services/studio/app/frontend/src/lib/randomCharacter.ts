// "🎲 랜덤 캐릭터": a short Danbooru-tag prompt for an original character (NoobAI / Illustrious).
// About a dozen core tags on purpose: long tag lists blur these models. Hair is long by default.
// Always rated "safe", and no outfits that NoobAI tends to make revealing: the first test of the button
// (maid, upper body, reaching out) came out with an exaggerated, low-cut outfit, and this is shown to everyone.

const pick = <T,>(list: readonly T[], rand: () => number): T => list[Math.floor(rand() * list.length)]
const chance = (p: number, rand: () => number) => rand() < p

const HAIR_COLORS = [
  'silver hair', 'white hair', 'black hair', 'light blue hair', 'pink hair', 'blonde hair', 'red hair',
  'purple hair', 'brown hair', 'green hair', 'black hair, red streaked hair', 'white hair, blue gradient hair',
] as const
const HAIRSTYLES = [
  'twintails', 'ponytail', 'side ponytail', 'single braid', 'hime cut', 'ahoge', 'hair ribbon',
  'hair flower', 'two side up', 'wavy hair',
] as const
const EYES = ['blue eyes', 'red eyes', 'green eyes', 'purple eyes', 'golden eyes', 'heterochromia', 'pink eyes', 'grey eyes'] as const
const OUTFITS = [
  'serafuku', 'oversized hoodie', 'kimono', 'long white dress, long sleeves', 'witch hat, black robe',
  'sweater, pleated skirt', 'military uniform', 'leather jacket, long pants', 'gothic dress, long sleeves',
  'lab coat', 'knight, silver armor', 'track jacket', 'sailor dress, long sleeves', 'cardigan, long skirt',
] as const
const EXPRESSIONS = ['smile', 'light smile', 'grin', 'closed eyes, smile', 'pout', 'smug', 'surprised', 'shy, blush'] as const
const POSES = ['standing', 'waving', 'peace sign', 'looking back', 'hand on own cheek', 'sitting', 'arms behind back', 'reaching out'] as const
const SCENES = [
  'simple background, white background', 'cherry blossoms, outdoors', 'night city, neon lights', 'classroom',
  'cafe, window', 'beach, sunset', 'library, bookshelf', 'starry sky, night', 'rain, umbrella', 'flower field',
] as const
const FRAMING = ['cowboy shot', 'upper body', 'full body'] as const

export function randomCharacterPrompt(rand: () => number = Math.random): string {
  const tags = ['safe', '1girl', 'solo', chance(0.7, rand) ? 'very long hair' : 'long hair', pick(HAIR_COLORS, rand)]
  if (chance(0.5, rand)) tags.push(pick(HAIRSTYLES, rand))
  tags.push(pick(EYES, rand), pick(OUTFITS, rand), pick(EXPRESSIONS, rand), pick(POSES, rand), pick(FRAMING, rand), pick(SCENES, rand))
  return tags.join(', ')
}

/** Small seeded generator (mulberry32) so the same seed always gives the same character. */
export function seededRandom(seed: number): () => number {
  let a = seed >>> 0
  return () => {
    a = (a + 0x6d2b79f5) >>> 0
    let t = a
    t = Math.imul(t ^ (t >>> 15), t | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

/** "오늘의 캐릭터": everyone sees the same character on the same day (KST date as the seed). */
export function todaysCharacterPrompt(now: Date = new Date()): string {
  const kst = new Date(now.getTime() + 9 * 3600 * 1000)
  const seed = kst.getUTCFullYear() * 10000 + (kst.getUTCMonth() + 1) * 100 + kst.getUTCDate()
  return randomCharacterPrompt(seededRandom(seed))
}
