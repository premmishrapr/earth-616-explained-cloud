import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const ROOT_DIR = path.resolve(__dirname, "..");

const REGISTRY_PATH = path.join(ROOT_DIR, "assets", "character_registry.json");
const LOCAL_VAULT_DIR = path.join(ROOT_DIR, "assets", "characters");
const CHAR_CACHE_DIR = path.join(ROOT_DIR, "cache", "characters");
const COVER_CACHE_DIR = path.join(ROOT_DIR, "cache", "covers");
const SUPERHERO_API_CACHE = path.join(ROOT_DIR, "cache", "superhero_api_all.json");
const PLACEHOLDER_DIR = path.join(ROOT_DIR, "cache", "placeholders");

const FANDOM_API_URL = "https://marvel.fandom.com/api.php";
const SUPERHERO_API_URL = "https://akabab.github.io/superhero-api/api/all.json";
const USER_AGENT = "Earth-616-Explained/1.0 (https://github.com/earth-616-explained-cloud)";
const IMAGE_EXTENSIONS = [".png", ".jpg", ".jpeg", ".webp"];

let memorySuperheroDb = null;

function slugify(value) {
  return (
    String(value || "episode")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "_")
      .replace(/^_+|_+$/g, "") || "episode"
  );
}

function normalizeToken(value) {
  return String(value || "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, " ")
    .trim();
}

function titleCaseFromKey(key) {
  return String(key || "character")
    .split("_")
    .filter(Boolean)
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
    .join(" ");
}

function escapeXml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

function findExistingImagesInDir(dir, baseKey) {
  if (!fs.existsSync(dir)) return [];
  const primary = [];
  const variants = [];

  for (const ext of IMAGE_EXTENSIONS) {
    const exactPath = path.join(dir, `${baseKey}${ext}`);
    if (fs.existsSync(exactPath) && fs.statSync(exactPath).size > 0) {
      primary.push(exactPath);
    }
  }

  const files = fs.readdirSync(dir).sort();
  const variantPattern = new RegExp(
    `^${baseKey.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}_(\\d+)\\.(png|jpe?g|webp)$`,
    "i"
  );
  for (const file of files) {
    if (variantPattern.test(file)) {
      const full = path.join(dir, file);
      if (fs.statSync(full).size > 0) {
        variants.push(full);
      }
    }
  }

  return [...primary, ...variants];
}

function findCachedFile(dir, slug) {
  if (!fs.existsSync(dir)) return null;
  for (const ext of IMAGE_EXTENSIONS) {
    const candidate = path.join(dir, `${slug}${ext}`);
    if (fs.existsSync(candidate) && fs.statSync(candidate).size > 1024) {
      return candidate;
    }
  }
  return null;
}

async function fetchJson(url) {
  const res = await fetch(url, {
    headers: {
      "User-Agent": USER_AGENT,
      Accept: "application/json",
    },
  });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status} fetching ${url}`);
  }
  return await res.json();
}

function detectImageExtension(contentType, buf, url) {
  const ct = String(contentType || "").toLowerCase();
  if (ct.includes("png")) return ".png";
  if (ct.includes("webp")) return ".webp";
  if (ct.includes("jpeg") || ct.includes("jpg")) return ".jpg";

  // Check magic bytes
  if (buf.length >= 4 && buf[0] === 0x89 && buf[1] === 0x50 && buf[2] === 0x4e && buf[3] === 0x47) {
    return ".png";
  }
  if (buf.length >= 3 && buf[0] === 0xff && buf[1] === 0xd8 && buf[2] === 0xff) {
    return ".jpg";
  }
  if (buf.length >= 12 && buf.toString("ascii", 0, 4) === "RIFF" && buf.toString("ascii", 8, 12) === "WEBP") {
    return ".webp";
  }

  const lowerUrl = String(url || "").toLowerCase();
  if (lowerUrl.includes(".png")) return ".png";
  if (lowerUrl.includes(".webp")) return ".webp";
  return ".jpg";
}

async function downloadImageToFile(imageUrl, targetDir, baseName) {
  fs.mkdirSync(targetDir, { recursive: true });
  const res = await fetch(imageUrl, {
    headers: {
      "User-Agent": USER_AGENT,
      Accept: "image/png,image/jpeg,image/webp,image/*,*/*;q=0.8",
    },
  });
  if (!res.ok) {
    throw new Error(`Failed to download image (${res.status}): ${imageUrl}`);
  }
  const contentType = res.headers.get("content-type") || "";
  const arrayBuf = await res.arrayBuffer();
  const buf = Buffer.from(arrayBuf);
  if (buf.length < 1024) {
    throw new Error(`Downloaded image too small (${buf.length} bytes): ${imageUrl}`);
  }

  const ext = detectImageExtension(contentType, buf, imageUrl);
  const outPath = path.join(targetDir, `${baseName}${ext}`);
  fs.writeFileSync(outPath, buf);
  return outPath;
}

async function fetchFandomPageImage(pageTitle) {
  if (!pageTitle) return null;
  const cleanTitle = String(pageTitle).trim().replace(/\s+/g, "_");
  const url =
    `${FANDOM_API_URL}?action=query&titles=${encodeURIComponent(cleanTitle)}` +
    `&prop=pageimages&piprop=original&redirects=1&format=json`;
  const data = await fetchJson(url);
  const pages = Object.values(data?.query?.pages || {});
  for (const page of pages) {
    if (!page || page.missing !== undefined) continue;
    const src = page.original?.source;
    if (src && typeof src === "string" && src.startsWith("http")) {
      return {
        pageTitle: page.title || cleanTitle,
        imageUrl: src,
        width: page.original?.width || null,
        height: page.original?.height || null,
      };
    }
  }
  return null;
}

async function searchFandomCharacterPage(displayName) {
  const query = `${displayName} Earth-616`;
  const url =
    `${FANDOM_API_URL}?action=query&list=search&srsearch=${encodeURIComponent(query)}` +
    `&srlimit=6&format=json`;
  const data = await fetchJson(url);
  const results = Array.isArray(data?.query?.search) ? data.query.search : [];
  if (results.length === 0) return null;

  const filtered = results.filter((r) => {
    const t = String(r.title || "");
    return !/\/(Gallery|Quotes|Appearances|Images|History)|Disambiguation/i.test(t);
  });
  const ranked = [...filtered].sort((a, b) => {
    const a616 = /\(Earth-616\)/i.test(a.title) ? 10 : 0;
    const b616 = /\(Earth-616\)/i.test(b.title) ? 10 : 0;
    const aExact = normalizeToken(a.title).includes(normalizeToken(displayName)) ? 5 : 0;
    const bExact = normalizeToken(b.title).includes(normalizeToken(displayName)) ? 5 : 0;
    return b616 + bExact - (a616 + aExact);
  });

  for (const hit of ranked.slice(0, 4)) {
    const found = await fetchFandomPageImage(hit.title);
    if (found?.imageUrl) return found;
  }
  return null;
}

async function resolveViaMarvelFandom(entry) {
  // 1. Exact fandom_page title lookup
  if (entry.fandom_page) {
    try {
      const exact = await fetchFandomPageImage(entry.fandom_page);
      if (exact?.imageUrl) {
        return { ...exact, method: "fandom_exact_page" };
      }
    } catch (err) {
      console.warn(`[character_engine] Marvel Fandom exact page warning (${entry.fandom_page}): ${err.message}`);
    }
  }

  // 2. Canonical Earth-616 search fallback on marvel.fandom.com/api.php
  try {
    const searched = await searchFandomCharacterPage(entry.display_name);
    if (searched?.imageUrl) {
      return { ...searched, method: "fandom_search_616" };
    }
  } catch (err) {
    console.warn(`[character_engine] Marvel Fandom search warning (${entry.display_name}): ${err.message}`);
  }

  return null;
}

async function loadSuperheroApiDatabase() {
  if (memorySuperheroDb) return memorySuperheroDb;

  if (fs.existsSync(SUPERHERO_API_CACHE) && fs.statSync(SUPERHERO_API_CACHE).size > 10000) {
    try {
      const cached = JSON.parse(fs.readFileSync(SUPERHERO_API_CACHE, "utf-8"));
      if (Array.isArray(cached) && cached.length > 0) {
        memorySuperheroDb = cached;
        return memorySuperheroDb;
      }
    } catch {
      // Re-fetch if cache corrupted
    }
  }

  const data = await fetchJson(SUPERHERO_API_URL);
  if (!Array.isArray(data)) {
    throw new Error("Superhero API returned unexpected non-array payload");
  }
  fs.mkdirSync(path.dirname(SUPERHERO_API_CACHE), { recursive: true });
  fs.writeFileSync(SUPERHERO_API_CACHE, JSON.stringify(data), "utf-8");
  memorySuperheroDb = data;
  return memorySuperheroDb;
}

async function resolveViaSuperheroApi(entry) {
  const db = await loadSuperheroApiDatabase();
  const marvelChars = db.filter((item) =>
    String(item?.biography?.publisher || "")
      .toLowerCase()
      .includes("marvel")
  );

  const candidates = new Set(
    [entry.display_name, ...(entry.aliases || [])]
      .map((s) => normalizeToken(s))
      .filter(Boolean)
  );

  let best = null;
  let bestScore = 0;

  for (const item of marvelChars) {
    const imgUrl = item?.images?.lg || item?.images?.md;
    if (!imgUrl) continue;

    const itemName = normalizeToken(item.name);
    const fullName = normalizeToken(item.biography?.fullName);
    const itemAliases = (Array.isArray(item.biography?.aliases) ? item.biography.aliases : []).map((a) =>
      normalizeToken(a)
    );

    let score = 0;
    if (candidates.has(itemName)) score = 100;
    else if (fullName && candidates.has(fullName)) score = 80;
    else if (itemAliases.some((a) => candidates.has(a))) score = 60;

    if (score > bestScore) {
      bestScore = score;
      best = { item, imageUrl: imgUrl };
    }
  }

  return best;
}

async function fetchSeriesCoverFromFandom(seriesName, partNumber) {
  const slug = slugify(`${seriesName}_${partNumber || 1}`);
  const cached = findCachedFile(COVER_CACHE_DIR, slug);
  if (cached) {
    return { path: cached, source: "cover_cache" };
  }

  const underscoreSeries = String(seriesName || "").trim().replace(/\s+/g, "_");
  const candidateTitles = [
    `${underscoreSeries}_Vol_1_${partNumber || 1}`,
    `${underscoreSeries}_Vol_1`,
    underscoreSeries,
  ];

  for (const title of candidateTitles) {
    try {
      const hit = await fetchFandomPageImage(title);
      if (hit?.imageUrl) {
        const downloaded = await downloadImageToFile(hit.imageUrl, COVER_CACHE_DIR, slug);
        return { path: downloaded, source: "fandom_cover_direct", pageTitle: hit.pageTitle };
      }
    } catch {
      // Try next title candidate
    }
  }

  const searchQueries = [
    `${seriesName} Vol 1 ${partNumber || 1}`,
    `${seriesName} Vol 1`,
    `${seriesName} comic`,
  ];

  for (const q of searchQueries) {
    try {
      const url =
        `${FANDOM_API_URL}?action=query&list=search&srsearch=${encodeURIComponent(q)}` +
        `&srlimit=8&format=json`;
      const data = await fetchJson(url);
      const results = Array.isArray(data?.query?.search) ? data.query.search : [];
      const filtered = results.filter(
        (r) => !/\/(Gallery|Quotes|Appearances)|Disambiguation/i.test(String(r.title || ""))
      );
      filtered.sort((a, b) => {
        const aVol = /Vol[_\s]\d+/i.test(a.title) ? 10 : 0;
        const bVol = /Vol[_\s]\d+/i.test(b.title) ? 10 : 0;
        return bVol - aVol;
      });
      for (const hit of filtered.slice(0, 4)) {
        const imgHit = await fetchFandomPageImage(hit.title);
        if (imgHit?.imageUrl) {
          const downloaded = await downloadImageToFile(imgHit.imageUrl, COVER_CACHE_DIR, slug);
          return { path: downloaded, source: "fandom_cover_search", pageTitle: imgHit.pageTitle };
        }
      }
    } catch (err) {
      console.warn(`[character_engine] Cover search warning (${q}): ${err.message}`);
    }
  }

  return null;
}

function generateCharacterPlaceholderSvg(characterKey, entry) {
  fs.mkdirSync(PLACEHOLDER_DIR, { recursive: true });
  const outPath = path.join(PLACEHOLDER_DIR, `${characterKey}.svg`);
  const displayName = (entry?.display_name || titleCaseFromKey(characterKey)).toUpperCase();
  const accent = entry?.accent_color || "#EF4444";
  const initials = displayName
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((w) => w[0])
    .join("");

  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="900" height="1200" viewBox="0 0 900 1200">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#090D16"/>
      <stop offset="55%" stop-color="#111827"/>
      <stop offset="100%" stop-color="#05070B"/>
    </linearGradient>
    <radialGradient id="aura" cx="50%" cy="42%" r="52%">
      <stop offset="0%" stop-color="${accent}" stop-opacity="0.55"/>
      <stop offset="70%" stop-color="${accent}" stop-opacity="0.10"/>
      <stop offset="100%" stop-color="#000000" stop-opacity="0"/>
    </radialGradient>
    <pattern id="benday" width="22" height="22" patternUnits="userSpaceOnUse">
      <circle cx="11" cy="11" r="3.4" fill="${accent}" fill-opacity="0.16"/>
    </pattern>
  </defs>
  <rect width="900" height="1200" fill="url(#bg)"/>
  <rect width="900" height="1200" fill="url(#benday)"/>
  <rect width="900" height="1200" fill="url(#aura)"/>
  <g stroke="${accent}" stroke-opacity="0.24" stroke-width="5">
    <line x1="450" y1="470" x2="40" y2="80"/>
    <line x1="450" y1="470" x2="860" y2="80"/>
    <line x1="450" y1="470" x2="20" y2="480"/>
    <line x1="450" y1="470" x2="880" y2="480"/>
    <line x1="450" y1="470" x2="90" y2="960"/>
    <line x1="450" y1="470" x2="810" y2="960"/>
  </g>
  <g transform="translate(450 510)">
    <polygon points="0,-290 210,-160 250,180 0,300 -250,180 -210,-160" fill="#0B1220" stroke="${accent}" stroke-width="8"/>
    <path d="M -210 340 C -205 140, -135 55, 0 55 C 135 55, 205 140, 210 340 Z" fill="#172033" stroke="#000000" stroke-width="10"/>
    <ellipse cx="0" cy="-65" rx="95" ry="120" fill="#1E293B" stroke="#000000" stroke-width="10"/>
    <polygon points="-58,-75 -14,-56 -48,-40" fill="${accent}"/>
    <polygon points="58,-75 14,-56 48,-40" fill="${accent}"/>
    <circle cx="0" cy="145" r="76" fill="${accent}" stroke="#000000" stroke-width="8"/>
    <text x="0" y="168" font-family="Impact, Arial Black, sans-serif" font-size="68" font-weight="900" fill="#090D16" text-anchor="middle">${escapeXml(initials)}</text>
  </g>
  <rect x="64" y="54" width="772" height="68" rx="8" fill="#FACC15" stroke="#000000" stroke-width="7"/>
  <text x="450" y="101" font-family="Impact, Arial Black, sans-serif" font-size="33" font-weight="900" fill="#090D16" text-anchor="middle" letter-spacing="2">EARTH-616 • OFFLINE TEST CARD</text>
  <rect x="52" y="965" width="796" height="170" rx="10" fill="#090D16" stroke="#000000" stroke-width="10"/>
  <rect x="64" y="977" width="772" height="146" rx="6" fill="#111827" stroke="${accent}" stroke-width="5"/>
  <text x="450" y="1055" font-family="Impact, Arial Black, sans-serif" font-size="56" font-weight="900" fill="#FFFFFF" text-anchor="middle" letter-spacing="2">${escapeXml(displayName)}</text>
  <text x="450" y="1102" font-family="Arial Black, sans-serif" font-size="23" font-weight="700" fill="${accent}" text-anchor="middle" letter-spacing="3">CANONICAL KEY: ${escapeXml(characterKey.toUpperCase())}</text>
</svg>`;

  fs.writeFileSync(outPath, svg, "utf-8");
  return outPath;
}

function generateCoverPlaceholderSvg(seriesName, year, issueTag, accent = "#10B981") {
  fs.mkdirSync(PLACEHOLDER_DIR, { recursive: true });
  const slug = slugify(`${seriesName}_${year || ""}`);
  const outPath = path.join(PLACEHOLDER_DIR, `cover_${slug}.svg`);
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="1080" height="1920" viewBox="0 0 1080 1920">
  <defs>
    <linearGradient id="cbg" x1="0" y1="0" x2="0.4" y2="1">
      <stop offset="0%" stop-color="#040810"/>
      <stop offset="50%" stop-color="#0F172A"/>
      <stop offset="100%" stop-color="#03050A"/>
    </linearGradient>
    <radialGradient id="cglow" cx="50%" cy="38%" r="55%">
      <stop offset="0%" stop-color="${accent}" stop-opacity="0.45"/>
      <stop offset="100%" stop-color="#000000" stop-opacity="0"/>
    </radialGradient>
    <pattern id="cbenday" width="28" height="28" patternUnits="userSpaceOnUse">
      <circle cx="14" cy="14" r="4" fill="${accent}" fill-opacity="0.14"/>
    </pattern>
  </defs>
  <rect width="1080" height="1920" fill="url(#cbg)"/>
  <rect width="1080" height="1920" fill="url(#cbenday)"/>
  <rect width="1080" height="1920" fill="url(#cglow)"/>
  <g stroke="${accent}" stroke-opacity="0.2" stroke-width="6">
    <line x1="540" y1="740" x2="0" y2="0"/>
    <line x1="540" y1="740" x2="1080" y2="0"/>
    <line x1="540" y1="740" x2="0" y2="1480"/>
    <line x1="540" y1="740" x2="1080" y2="1480"/>
  </g>
  <rect x="60" y="180" width="960" height="1560" fill="none" stroke="${accent}" stroke-opacity="0.25" stroke-width="8"/>
  <text x="540" y="960" font-family="Impact, Arial Black, sans-serif" font-size="78" fill="#FFFFFF" fill-opacity="0.10" text-anchor="middle">${escapeXml((seriesName || "EARTH-616").toUpperCase())}</text>
  <text x="540" y="1030" font-family="Arial Black, sans-serif" font-size="32" fill="${accent}" fill-opacity="0.25" text-anchor="middle">${escapeXml((issueTag || "").toUpperCase())}</text>
</svg>`;
  fs.writeFileSync(outPath, svg, "utf-8");
  return outPath;
}

export async function resolveSingleCharacter(characterKey, entry, registry, allowPlaceholder) {
  // Layer 1: Local Custom Art Vault (assets/characters/<character_key>.(png|jpg|jpeg|webp))
  const localImages = findExistingImagesInDir(LOCAL_VAULT_DIR, characterKey);
  if (localImages.length > 0) {
    return {
      character_key: characterKey,
      display_name: entry.display_name,
      accent_color: entry.accent_color,
      source_layer: "layer1_local_vault",
      primary_path: localImages[0],
      variant_paths: localImages,
    };
  }

  // Check cached download in cache/characters/
  const cachedExact = findCachedFile(CHAR_CACHE_DIR, characterKey);
  if (cachedExact) {
    return {
      character_key: characterKey,
      display_name: entry.display_name,
      accent_color: entry.accent_color,
      source_layer: "layer2_cache",
      primary_path: cachedExact,
      variant_paths: [cachedExact],
    };
  }

  // Layer 2: Marvel Database MediaWiki API (marvel.fandom.com/api.php)
  const fandomHit = await resolveViaMarvelFandom(entry);
  if (fandomHit?.imageUrl) {
    const downloaded = await downloadImageToFile(fandomHit.imageUrl, CHAR_CACHE_DIR, characterKey);
    return {
      character_key: characterKey,
      display_name: entry.display_name,
      accent_color: entry.accent_color,
      source_layer: `layer2_marvel_fandom_${fandomHit.method}`,
      fandom_page: fandomHit.pageTitle,
      primary_path: downloaded,
      variant_paths: [downloaded],
    };
  }

  // Try canonical base_character_key on Layer 1 / cache / Layer 2 before Layer 3 fallback
  const baseKey = entry.base_character_key;
  if (baseKey && baseKey !== characterKey) {
    const baseLocal = findExistingImagesInDir(LOCAL_VAULT_DIR, baseKey);
    if (baseLocal.length > 0) {
      return {
        character_key: characterKey,
        display_name: entry.display_name,
        accent_color: entry.accent_color,
        source_layer: "layer1_local_vault_base",
        base_character_key: baseKey,
        primary_path: baseLocal[0],
        variant_paths: baseLocal,
      };
    }

    const baseCached = findCachedFile(CHAR_CACHE_DIR, baseKey);
    if (baseCached) {
      return {
        character_key: characterKey,
        display_name: entry.display_name,
        accent_color: entry.accent_color,
        source_layer: "layer2_cache_base",
        base_character_key: baseKey,
        primary_path: baseCached,
        variant_paths: [baseCached],
      };
    }

    const baseEntry = registry[baseKey] || {
      display_name: titleCaseFromKey(baseKey),
      fandom_page: `${titleCaseFromKey(baseKey).replace(/\s+/g, "_")}_(Earth-616)`,
      aliases: [],
    };
    const baseFandomHit = await resolveViaMarvelFandom(baseEntry);
    if (baseFandomHit?.imageUrl) {
      const downloaded = await downloadImageToFile(baseFandomHit.imageUrl, CHAR_CACHE_DIR, baseKey);
      return {
        character_key: characterKey,
        display_name: entry.display_name,
        accent_color: entry.accent_color,
        source_layer: `layer2_marvel_fandom_base_${baseFandomHit.method}`,
        base_character_key: baseKey,
        fandom_page: baseFandomHit.pageTitle,
        primary_path: downloaded,
        variant_paths: [downloaded],
      };
    }
  }

  // Layer 3: Free open Superhero API JSON (Marvel publisher + character name match)
  try {
    const shHit = await resolveViaSuperheroApi(entry);
    if (shHit?.imageUrl) {
      const downloaded = await downloadImageToFile(shHit.imageUrl, CHAR_CACHE_DIR, characterKey);
      return {
        character_key: characterKey,
        display_name: entry.display_name,
        accent_color: entry.accent_color,
        source_layer: "layer3_superhero_api",
        superhero_api_id: shHit.item.id,
        superhero_api_name: shHit.item.name,
        primary_path: downloaded,
        variant_paths: [downloaded],
      };
    }
    if (baseKey && baseKey !== characterKey && registry[baseKey]) {
      const shBaseHit = await resolveViaSuperheroApi(registry[baseKey]);
      if (shBaseHit?.imageUrl) {
        const downloaded = await downloadImageToFile(shBaseHit.imageUrl, CHAR_CACHE_DIR, baseKey);
        return {
          character_key: characterKey,
          display_name: entry.display_name,
          accent_color: entry.accent_color,
          source_layer: "layer3_superhero_api_base",
          base_character_key: baseKey,
          superhero_api_id: shBaseHit.item.id,
          superhero_api_name: shBaseHit.item.name,
          primary_path: downloaded,
          variant_paths: [downloaded],
        };
      }
    }
  } catch (err) {
    console.warn(`[character_engine] Superhero API fallback warning (${characterKey}): ${err.message}`);
  }

  // Offline smoke test guard (never used in production unless --allow-placeholder is explicitly passed)
  if (allowPlaceholder) {
    const placeholderPath = generateCharacterPlaceholderSvg(characterKey, entry);
    return {
      character_key: characterKey,
      display_name: entry.display_name,
      accent_color: entry.accent_color,
      source_layer: "offline_test_placeholder",
      primary_path: placeholderPath,
      variant_paths: [placeholderPath],
    };
  }

  throw new Error(
    `Cannot resolve authentic Marvel artwork for "${characterKey}" (${entry.display_name}) from Layer 1 (local), ` +
      `Layer 2 (marvel.fandom.com), or Layer 3 (Superhero API). Add local art at assets/characters/${characterKey}.png.`
  );
}

export async function resolveEpisodeAssets({
  scriptData,
  outManifestPath = path.join(ROOT_DIR, "data", "assets_manifest.json"),
  allowPlaceholder = false,
}) {
  if (!fs.existsSync(REGISTRY_PATH)) {
    throw new Error(`Character registry not found at ${REGISTRY_PATH}`);
  }
  const registryRaw = JSON.parse(fs.readFileSync(REGISTRY_PATH, "utf-8"));
  const registry = registryRaw.characters || {};

  const requiredKeys = new Set();
  for (const k of scriptData.allowed_character_keys || []) {
    if (k) requiredKeys.add(String(k));
  }
  for (const shot of scriptData.shots || []) {
    if (shot?.character_key) requiredKeys.add(String(shot.character_key));
    if (shot?.secondary_character_key) requiredKeys.add(String(shot.secondary_character_key));
  }
  if (scriptData.lead_character_key) {
    requiredKeys.add(String(scriptData.lead_character_key));
  }

  const resolvedCharacters = {};
  for (const key of requiredKeys) {
    const dynamicMeta = scriptData.character_metadata?.[key] || {};
    const entry = registry[key] || {
      display_name: dynamicMeta.display_name || titleCaseFromKey(key),
      fandom_page: dynamicMeta.fandom_page || `${(dynamicMeta.display_name || titleCaseFromKey(key)).replace(/\s+/g, "_")}_(Earth-616)`,
      base_character_key: dynamicMeta.base_character_key || key,
      accent_color: dynamicMeta.accent_color || "#EF4444",
      aliases: dynamicMeta.aliases || [],
    };
    resolvedCharacters[key] = await resolveSingleCharacter(key, entry, registry, allowPlaceholder);
  }

  // Fetch Comic Series Cover from marvel.fandom.com/api.php for Layer 1 parallax backdrop
  const seriesName = scriptData.series_name || scriptData.seriesName || "Marvel Comics";
  const year = scriptData.year || "";
  const partNumber = scriptData.part_number || 1;
  const issueTag = scriptData.shots?.[0]?.issue_tag || `${seriesName.toUpperCase()} • ${year || "EARTH-616"}`;

  let coverInfo = null;
  try {
    coverInfo = await fetchSeriesCoverFromFandom(seriesName, partNumber);
  } catch (err) {
    console.warn(`[character_engine] Marvel Fandom cover lookup warning: ${err.message}`);
  }

  if (!coverInfo) {
    const leadKey = scriptData.lead_character_key || Array.from(requiredKeys)[0];
    const leadAccent = resolvedCharacters[leadKey]?.accent_color || "#10B981";
    const fallbackCover = generateCoverPlaceholderSvg(seriesName, year, issueTag, leadAccent);
    coverInfo = { path: fallbackCover, source: "themed_backdrop_fallback" };
  }

  const manifest = {
    generated_at: new Date().toISOString(),
    series_name: seriesName,
    cover_path: coverInfo.path,
    cover_source: coverInfo.source,
    characters: resolvedCharacters,
  };

  if (outManifestPath) {
    fs.mkdirSync(path.dirname(outManifestPath), { recursive: true });
    fs.writeFileSync(outManifestPath, JSON.stringify(manifest, null, 2), "utf-8");
  }

  return manifest;
}

function parseCliArgs(argv) {
  const args = {
    script: path.join(ROOT_DIR, "data", "script.json"),
    out: path.join(ROOT_DIR, "data", "assets_manifest.json"),
    allowPlaceholder: false,
    testCharacter: "",
  };
  for (let i = 0; i < argv.length; i++) {
    const token = argv[i];
    if (token === "--script" && argv[i + 1]) {
      args.script = path.resolve(ROOT_DIR, argv[++i]);
    } else if (token === "--out" && argv[i + 1]) {
      args.out = path.resolve(ROOT_DIR, argv[++i]);
    } else if (token === "--allow-placeholder") {
      args.allowPlaceholder = true;
    } else if (token === "--test-character" && argv[i + 1]) {
      args.testCharacter = String(argv[++i]).trim();
    }
  }
  return args;
}

if (process.argv[1] && path.resolve(process.argv[1]) === __filename) {
  (async () => {
    const args = parseCliArgs(process.argv.slice(2));
    if (args.testCharacter) {
      const registryRaw = JSON.parse(fs.readFileSync(REGISTRY_PATH, "utf-8"));
      const registry = registryRaw.characters || {};
      const entry = registry[args.testCharacter];
      if (!entry) {
        console.error(`[character_engine] Unknown registry key: ${args.testCharacter}`);
        process.exit(1);
      }
      const res = await resolveSingleCharacter(args.testCharacter, entry, registry, args.allowPlaceholder);
      console.log(JSON.stringify(res, null, 2));
      return;
    }

    if (!fs.existsSync(args.script)) {
      console.error(`[character_engine] Script file not found: ${args.script}`);
      process.exit(1);
    }
    const scriptData = JSON.parse(fs.readFileSync(args.script, "utf-8"));
    const manifest = await resolveEpisodeAssets({
      scriptData,
      outManifestPath: args.out,
      allowPlaceholder: args.allowPlaceholder,
    });
    console.log(
      `[character_engine] Resolved ${Object.keys(manifest.characters).length} character(s) and cover (${manifest.cover_source}) -> ${args.out}`
    );
  })().catch((err) => {
    console.error(`[character_engine] Fatal error: ${err.message}`);
    process.exit(1);
  });
}
