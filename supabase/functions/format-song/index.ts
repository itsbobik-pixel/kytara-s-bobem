// Edge Function „format-song“: převede vložený text písničky (z webu, z PDF, s akordy nad řádky…)
// do formátu, který umí přečíst „+ Přidat song“ (části [Sloka], akordy [Am] přímo v textu).
// Klíč ANTHROPIC_API_KEY je jen v Supabase (Edge Functions → Secrets), nikdy ve webu.
import "jsr:@supabase/functions-js/edge-runtime.d.ts";
import Anthropic from "npm:@anthropic-ai/sdk";
import { createClient } from "npm:@supabase/supabase-js@2";

const MAX_CHARS = 20000;
const AI_PER_DAY = 30;

const SYSTEM = `Převádíš text písničky s akordy do jednotného formátu pro zpěvník. Odpovíš JEN převedeným textem, bez úvodu, bez komentářů, bez \`\`\`.

Formát:
- Úplně první řádek odpovědi je vždy: "@@ Interpret | Název". Interpreta a název vezmi z vloženého textu (nadpis, "Interpret - Název" nahoře…) nebo ze zadání; když je tam nejsou, doplň je jen tehdy, když píseň podle textu bezpečně poznáš. Co nevíš, nech prázdné (např. "@@ | "). Řádky s interpretem a názvem pak už do textu písně nepiš.
- Každá část začíná na samostatném řádku štítkem: [Intro], [Sloka], [Předrefrén], [Refrén], [Bridge], [Mezihra], [Sólo], [Outro]. Číslo sloky nepiš. Mezi částmi jeden prázdný řádek.
- Akordy piš přímo do textu do hranatých závorek těsně před slabiku, na které zazní: "[Am]Když ti svoje [G]záda". Když byly akordy nad řádkem, umísti každý akord na to písmeno, nad kterým stál.
- DŮLEŽITÉ: Akordy, které už stojí v textu v hranatých závorkách ([Am], [G7]…), jsou na správném místě. NIKDY je neposouvej, nemaž ani nepřidávej – nech je přesně mezi stejnými písmeny. Při rozepisování opakování je zkopíruj na stejná místa.
- Akord před začátkem zpívaného řádku dej na začátek řádku. Akordy bez textu (intro, mezihra, outro, sólo) napiš na samostatný řádek: "[Am] [G] [F] [G]".
- Názvy akordů opiš přesně tak, jak jsou (H, B, Bb, Am7, C/G… neměň), jen odstraň závorky, kytarové hmaty a taby.

Pravidla:
- Slova písně NIKDY neměň, nepřidávej ani neopravuj (ani pravopis). Jen přesuň akordy a štítky.
- Rozepiš všechna opakování: když je tam jen "[Ref.]", "R:", "Refrén 2x", "|: ... :|", "2x", "[2.]" apod., vypiš opakovanou část celou znovu tolikrát, kolikrát se zpívá – i s akordy, jak byly u prvního výskytu. Štítek části bez textu za sebou (např. "[Refrén]" a hned další štítek nebo konec) znamená opakování té části – vypiš ji celou.
- Smaž balast: reklamy, odkazy, poznámky webu, "Capo", tabulatury, časy titulků (00:01:02,000 -->), jména mluvčích, čísla řádků.
- Když text nemá štítky částí, urči je sám: opakovaný blok = [Refrén], ostatní = [Sloka]. Když nevíš, dej [Sloka].
- Když text nemá žádné akordy, žádné nevymýšlej – vrať jen text se štítky.
- Jeden verš = jeden řádek. Moc dlouhé řádky (víc než ~60 znaků) rozděl na verše podle rýmu a smyslu.`;

const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { ...cors, "Content-Type": "application/json" } });

Deno.serve(async (req: Request) => {
  if (req.method === "OPTIONS") return new Response("ok", { headers: cors });
  if (req.method !== "POST") return json({ error: "Jen POST." }, 405);

  // jen přihlášení (ne anonymní host)
  const auth = req.headers.get("Authorization") || "";
  const sb = createClient(Deno.env.get("SUPABASE_URL")!, Deno.env.get("SUPABASE_ANON_KEY")!, {
    global: { headers: { Authorization: auth } },
  });
  const { data: u } = await sb.auth.getUser();
  if (!u?.user || u.user.is_anonymous) return json({ error: "Nejdřív se přihlas." }, 401);

  const key = Deno.env.get("ANTHROPIC_API_KEY");
  if (!key) return json({ error: "AI zatím není nastavená (chybí klíč)." }, 503);

  let body: { text?: string; title?: string; artist?: string };
  try { body = await req.json(); } catch { return json({ error: "Špatný požadavek." }, 400); }
  const text = (body.text || "").replace(/\r/g, "").trim();
  if (!text) return json({ error: "Prázdný text." }, 400);
  if (text.length > MAX_CHARS) return json({ error: `Text je moc dlouhý (max ${MAX_CHARS} znaků).` }, 413);

  // zatím jen admin (přidávání songů pro ostatní je vypnuté); limit 30 převodů za 24 h by platil pro ostatní
  const { data: admin } = await sb.rpc("is_admin");
  if (!admin) return json({ error: "AI převod je zatím jen pro správce." }, 403);
  if (!admin) {
    const since = new Date(Date.now() - 86400000).toISOString();
    const { count } = await sb.from("ai_calls").select("id", { count: "exact", head: true })
      .eq("user_id", u.user.id).gte("created_at", since);
    if ((count ?? 0) >= AI_PER_DAY) return json({ error: `Za den můžeš AI použít nejvýš ${AI_PER_DAY}×. Zkus to zítra.` }, 429);
  }
  await sb.from("ai_calls").insert({ user_id: u.user.id });

  const head = [body.artist, body.title].filter(Boolean).join(" – ");
  const client = new Anthropic({ apiKey: key });
  // odpověď posíláme průběžně (stream) – web text vypisuje, jak ho AI píše.
  // Chyba během psaní přijde na konci jako "⟦CHYBA⟧zpráva".
  const errMsg = (e: unknown) =>
    e instanceof Anthropic.AuthenticationError ? "Klíč k AI nefunguje."
    : e instanceof Anthropic.RateLimitError ? "AI je teď vytížená, zkus to za chvíli."
    : e instanceof Anthropic.APIError ? `AI hlásí chybu ${e.status}.`
    : "AI se nepodařilo zavolat.";
  const enc = new TextEncoder();
  const stream_ = new ReadableStream({
    async start(ctrl) {
      const send = (t: string) => ctrl.enqueue(enc.encode(t));
      try {
        const stream = client.messages.stream({
          model: "claude-haiku-5-5",
          max_tokens: 16000,
          output_config: { effort: "low" },
          system: SYSTEM,
          messages: [{ role: "user", content: (head ? `Písnička: ${head}\n\n` : "") + "Text k převedení:\n\n" + text }],
        });
        for await (const ev of stream) {
          if (ev.type === "content_block_delta" && ev.delta.type === "text_delta") send(ev.delta.text);
        }
        const fin = await stream.finalMessage();
        if (fin.stop_reason === "refusal") send("⟦CHYBA⟧AI tenhle text odmítla zpracovat.");
        else if (fin.stop_reason === "max_tokens") send("⟦CHYBA⟧Text je na AI moc dlouhý.");
      } catch (e) {
        send("⟦CHYBA⟧" + errMsg(e));
      }
      ctrl.close();
    },
  });
  return new Response(stream_, { headers: { ...cors, "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-cache" } });
});
