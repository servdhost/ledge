// Traffic shaped on dim-platform's production logs (Dec 2026):
//
// - About 55% of requests go to a long tail of article URLs that are rarely
//   requested twice (crawlers walking the archive). These are cache misses
//   that each add a new entry.
// - The rest go to a hot set: the home page, section pages and recent
//   articles, across the project's hostnames. These are mostly hits.
// - 85% of requests accept gzip, about 1.5% are HEAD, about 1.5% have a
//   trailing slash (301, never cached) and about 1% carry utm_ query strings
//   (separate cache keys).
// - A small share are PURGE requests for hot URLs, as Craft sends on save.
//
// The URL sequence depends only on SEED and the iteration number, so two runs
// with the same settings send the same requests in the same order.

import http from 'k6/http';
import exec from 'k6/execution';
import { Counter } from 'k6/metrics';

const env = (name, fallback) => (__ENV[name] !== undefined && __ENV[name] !== '' ? __ENV[name] : fallback);

const TARGET = env('TARGET', 'http://nginx:8080');
const RPS = Number(env('RPS', 100));
const DURATION = env('DURATION', '10m');
const SEED = Number(env('SEED', 1));
const TAIL_SHARE = Number(env('TAIL_SHARE', 0.55));
const TAIL_SPACE = Number(env('TAIL_SPACE', 770000));
const HOT_ARTICLES = Number(env('HOT_ARTICLES', 300));
const GZIP_SHARE = Number(env('GZIP_SHARE', 0.85));
const HEAD_SHARE = Number(env('HEAD_SHARE', 0.015));
const PURGE_SHARE = Number(env('PURGE_SHARE', 0.002));
const MAX_VUS = Number(env('MAX_VUS', 400));
const RUN_ID = env('RUN_ID', 'adhoc');

export const options = {
    discardResponseBodies: true,
    // Spread connections over nginx replicas (one IP each).
    dns: { ttl: '0', select: 'roundRobin', policy: 'onlyIPv4' },
    scenarios: {
        traffic: {
            executor: 'constant-arrival-rate',
            rate: RPS,
            timeUnit: '1s',
            duration: DURATION,
            preAllocatedVUs: Math.min(MAX_VUS, Math.max(20, RPS * 2)),
            maxVUs: MAX_VUS,
        },
    },
    summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'p(99)', 'max'],
};

const cacheHit = new Counter('ledge_cache_hit');
const cacheMiss = new Counter('ledge_cache_miss');
const cacheOther = new Counter('ledge_cache_other');
const serverErrors = new Counter('server_errors');

// Hostnames by share of requests.
const HOSTS = [
    ['www.dutchitchannel.nl', 0.64],
    ['www.dutchitleaders.nl', 0.27],
    ['dutchitchannel.nl', 0.05],
    ['executive-people.nl', 0.02],
    ['dutchitleaders.nl', 0.01],
    ['www.executive-people.nl', 0.01],
];

const SECTIONS = [
    '/nieuws', '/interview', '/video', '/people', '/blog', '/research',
    '/partners', '/evenementen', '/agenda', '/zoeken', '/magazines',
    '/projecten', '/feed.rss', '/rss/news.rss',
];

const TAIL_SECTIONS = [
    ['/news', 0.80], ['/interview', 0.05], ['/video', 0.05],
    ['/people', 0.03], ['/blog', 0.03], ['/research', 0.02], ['/partners', 0.02],
];

const USER_AGENTS = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36',
    'Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)',
    'Mozilla/5.0 (compatible; ExaSearchBot/1.0; +https://crawler.exa.ai/)',
    'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148',
];

// mulberry32
function rng(seed) {
    let a = seed >>> 0;
    return function () {
        a = (a + 0x6D2B79F5) >>> 0;
        let t = a;
        t = Math.imul(t ^ (t >>> 15), t | 1);
        t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
}

function weighted(r, table) {
    let x = r();
    for (const [value, w] of table) {
        if (x < w) return value;
        x -= w;
    }
    return table[table.length - 1][0];
}

// Approximately Zipf-distributed rank in [0, n): rank k has weight 1/(k+1).
// Inverts the harmonic number H(k) ~ ln(k) + gamma.
function zipf(r, n) {
    const gamma = 0.5772156649;
    const k = Math.floor(Math.exp(r() * (Math.log(n) + gamma) - gamma));
    return Math.max(0, Math.min(n - 1, k - 1));
}

function hotArticle(r) {
    const id = TAIL_SPACE - zipf(r, HOT_ARTICLES);
    return `/news/${id}/${slugFor(id)}`;
}

function slugFor(id) {
    return 'artikel-' + id.toString(36) + '-' + (id % 97).toString(36);
}

function pickPath(r) {
    if (r() < TAIL_SHARE) {
        const section = weighted(r, TAIL_SECTIONS);
        const id = 1 + Math.floor(r() * TAIL_SPACE);
        return `${section}/${id}/${slugFor(id)}`;
    }
    const x = r();
    if (x < 0.14) return '/';
    if (x < 0.42) return SECTIONS[zipf(r, SECTIONS.length)];
    return hotArticle(r);
}

export default function () {
    const i = exec.scenario.iterationInTest;
    const r = rng(SEED * 1000003 + i);

    const host = weighted(r, HOSTS);
    let path = pickPath(r);

    const variant = r();
    if (variant < 0.015 && path !== '/') {
        path += '/';
    } else if (variant < 0.027) {
        path += '?utm_source=linkedin&utm_medium=social&utm_campaign=' + Math.floor(r() * 50);
    }

    const headers = {
        Host: host,
        'X-Forwarded-Proto': 'https',
        'User-Agent': USER_AGENTS[Math.floor(r() * USER_AGENTS.length)],
    };
    if (r() < GZIP_SHARE) headers['Accept-Encoding'] = 'gzip, deflate, br';

    const m = r();
    let method = 'GET';
    if (m < PURGE_SHARE) {
        method = 'PURGE';
        path = r() < 0.5 ? '/' : hotArticle(r);
    } else if (m < PURGE_SHARE + HEAD_SHARE) {
        method = 'HEAD';
        // The production handler turns HEAD into GET, so nginx sends a body
        // after the HEAD response. Close the connection rather than reuse it.
        headers.Connection = 'close';
    }

    const res = http.request(method, TARGET + path, null, {
        headers,
        redirects: 0,
        timeout: '130s',
        tags: { name: method },
    });

    if (res.status >= 500 || res.status === 0) serverErrors.add(1);
    if (method === 'GET' || method === 'HEAD') {
        const xc = res.headers['X-Cache'] || '';
        if (xc.indexOf('HIT') === 0) cacheHit.add(1);
        else if (xc.indexOf('MISS') === 0) cacheMiss.add(1);
        else cacheOther.add(1);
    }
}

export function handleSummary(data) {
    return {
        [`/runs/${RUN_ID}/k6-summary.json`]: JSON.stringify(data, null, 2),
        stdout: textSummary(data),
    };
}

function textSummary(data) {
    const m = data.metrics;
    const val = (name, key) => (m[name] && m[name].values[key] !== undefined ? m[name].values[key] : 0);
    const hits = val('ledge_cache_hit', 'count');
    const misses = val('ledge_cache_miss', 'count');
    const lines = [
        '',
        `requests:      ${val('http_reqs', 'count')} (${val('http_reqs', 'rate').toFixed(1)}/s)`,
        `cache hits:    ${hits}  misses: ${misses}  hit ratio: ${hits + misses ? (100 * hits / (hits + misses)).toFixed(1) : 0}%`,
        `5xx/failed:    ${val('server_errors', 'count')}`,
        `latency p50:   ${val('http_req_duration', 'p(50)').toFixed(1)} ms  p95: ${val('http_req_duration', 'p(95)').toFixed(1)} ms`,
        `dropped iters: ${val('dropped_iterations', 'count')}`,
        '',
    ];
    return lines.join('\n');
}
