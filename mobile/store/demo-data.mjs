/** Invented letters and people for the App Store pictures, in the two languages of the listing. */

const day = (ago) => new Date(Date.now() - ago * 86_400_000).toISOString();

export const LETTERS = {
  de: [
    { id: 1, who: "anna", from: "Stadtwerke Neustadt", title: "Abrechnung Strom 2026", type: "Rechnung", amount: "84,20 €", color: "#1550c4", mark: "bolt", ago: 0 },
    { id: 2, who: "ben", from: "Zahnarztpraxis Dr. Lindner", title: "Rechnung Zahnreinigung", type: "Rechnung", amount: "96,00 €", color: "#00796b", mark: "tooth", ago: 1 },
    { id: 3, who: "mia", from: "Musikschule Allegro", title: "Stundenplan ab Februar", type: "Brief", amount: null, color: "#8a3ffc", mark: "note", ago: 1 },
    { id: 4, who: "karl", from: "Hausverwaltung Sommer", title: "Einladung zur Versammlung", type: "Einladung", amount: null, color: "#2e7d32", mark: "house", ago: 2 },
    { id: 5, who: "anna", from: "Nordlicht Versicherung", title: "Beitrag Hausrat 2027", type: "Versicherung", amount: "112,50 €", color: "#123a5c", mark: "shield", ago: 2 },
    { id: 6, who: "ben", from: "Autohaus Berger", title: "Termin für die Inspektion", type: "Brief", amount: null, color: "#b3261e", mark: "car", ago: 3 },
    { id: 7, who: null, from: "Sportverein Grün-Weiß", title: "Beitrag Sportverein", type: "Rechnung", amount: "60,00 €", color: "#2e7d32", mark: "leaf", ago: 0 },
    { id: 8, who: "anna", from: "Stadtbibliothek Neustadt", title: "Dein neuer Ausweis", type: "Brief", amount: null, color: "#a04800", mark: "book", ago: 5 },
  ],
  en: [
    { id: 1, who: "anna", from: "Newtown Energy", title: "Electricity bill 2026", type: "Invoice", amount: "€84.20", color: "#1550c4", mark: "bolt", ago: 0 },
    { id: 2, who: "ben", from: "Lindner Dental Practice", title: "Invoice dental cleaning", type: "Invoice", amount: "€96.00", color: "#00796b", mark: "tooth", ago: 1 },
    { id: 3, who: "mia", from: "Allegro Music School", title: "Timetable from February", type: "Letter", amount: null, color: "#8a3ffc", mark: "note", ago: 1 },
    { id: 4, who: "karl", from: "Summer Property Services", title: "Invitation to the meeting", type: "Invitation", amount: null, color: "#2e7d32", mark: "house", ago: 2 },
    { id: 5, who: "anna", from: "Northlight Insurance", title: "Home insurance 2027", type: "Insurance", amount: "€112.50", color: "#123a5c", mark: "shield", ago: 2 },
    { id: 6, who: "ben", from: "Berger Motors", title: "Your service appointment", type: "Letter", amount: null, color: "#b3261e", mark: "car", ago: 3 },
    { id: 7, who: null, from: "Green-White Sports Club", title: "Membership fee", type: "Invoice", amount: "€60.00", color: "#2e7d32", mark: "leaf", ago: 0 },
    { id: 8, who: "anna", from: "Newtown Library", title: "Your new library card", type: "Letter", amount: null, color: "#a04800", mark: "book", ago: 5 },
  ],
};

const TEXT = {
  de: {
    grandpa: "Opa Karl", family: "Familie Sonntag", who: "Für wen ist dieser Brief?", answer: "Antworten",
    excerpt: "Guten Tag Anna Sonntag, hier ist Ihre Abrechnung für 2026. Sie haben 2.140 Kilowattstunden verbraucht. Bitte überweisen Sie 84,20 € bis zum 31. Januar 2027.",
  },
  en: {
    grandpa: "Grandpa Karl", family: "The Sonntag family", who: "Who is this letter for?", answer: "Answer",
    excerpt: "Dear Anna Sonntag, this is your bill for 2026. You used 2,140 kilowatt hours. Please transfer €84.20 by 31 January 2027.",
  },
};

/** The answer to one request of the app, or undefined when the demo does not know it. */
export function answer(path, query, lang) {
  const text = TEXT[lang];
  const letters = LETTERS[lang];
  const people = [
    { id: "anna", name: "Anna", color: "peach", is_self: true },
    { id: "ben", name: "Ben", color: "sky" },
    { id: "mia", name: "Mia", color: "sun" },
    { id: "karl", name: text.grandpa, color: "mint" },
  ];
  const own = (id) => letters.filter((letter) => letter.who === id);
  const done = { status: "completed", last_step: null, has_errors: false, total_steps: 6 };
  const open = letters.find((letter) => letter.who === null);
  const file = /^\/api\/files\/(\d+)$/.exec(path);
  if (file) {
    const letter = letters.find((one) => one.id === Number(file[1]));
    return {
      file: {
        id: letter.id, filehash: "0".repeat(64), original_filename: `${letter.title}.pdf`, local_filename: "",
        file_size: 184_320, mime_type: "application/pdf", created_at: day(letter.ago),
      },
      processing_status: done, logs: [], files_on_disk: { original: true, processed: true },
      document: {
        title: letter.title, document_type: letter.type, date: day(letter.ago + 2).slice(0, 10), sender: letter.from,
        recipient: "Anna Sonntag", amount: letter.amount, language: lang, filename: null, tags: [],
      },
      destinations: [
        { destination: "dropbox", step_name: "", status: "success", error: null, updated_at: day(0), label: "Dropbox", kind: "DROPBOX" },
        { destination: "nextcloud", step_name: "", status: "success", error: null, updated_at: day(0), label: "Nextcloud", kind: "NEXTCLOUD" },
      ],
      text_excerpt: text.excerpt, text_length: text.excerpt.length,
    };
  }
  switch (path) {
    case "/api/mobile/whoami":
      return { owner_id: "anna", display_name: "Anna", email: "anna@example.org", avatar_url: null, is_admin: false, preferred_language: lang, interface: "next", interface_switchable: false };
    case "/api/onboarding/status":
      return { completed: true, step: 8 };
    case "/api/profile":
      return { ai_processing_enabled: true, ai_processing_choice: true, ai_consent_open: false };
    case "/api/data-processors":
      return { processors: [] };
    case "/api/tribes/active":
      return { tribes: [] };
    case "/api/branding":
      return {};
    case "/api/attention/summary":
      return { failed: 0, delivery: 0, review: 1, total: 1 };
    case "/api/mobile/start":
      return {
        greeting_name: "Anna", letters: letters.length, new_letters: letters.length, added: letters.length, open_total: 1, lead: null,
        compartments: people.map((person) => ({
          person, new: own(person.id).length, added: own(person.id).length, total: own(person.id).length,
          letters: [...own(person.id), ...letters].slice(0, 3).map((letter) => ({ file_id: letter.id, is_new: true })),
        })),
        cards: [{ key: "assign_person", path: "/questions", file_id: open.id, title: open.title, more: 0, count: null, action: text.answer }],
      };
    case "/api/mobile/questions":
      return {
        questions: [{
          kind: "who", file_id: open.id, tribe_id: "t1", title: open.title, likely: people.slice(0, 2),
          reasons: [{ signal: "address", value: text.family, name: "" }], members: people,
        }],
        total: 1, rescan_replaces: false,
      };
    case `/api/attention/letters/${open.id}/mark`:
      return { left: 7, top: 17.8, width: 22, height: 3 };
    case "/api/mobile/letters": {
      const person = people.find((one) => one.id === query.get("person")) ?? people[0];
      const rows = [...own(person.id), ...letters.filter((letter) => letter.who && letter.who !== person.id).slice(0, 2)];
      return {
        person, total: rows.length, page: 1, pages: 1, counts: { new: 3, shared: 2, all: rows.length },
        letters: rows.map((letter) => ({
          file_id: letter.id, title: letter.title, sender: letter.from, arrived: day(letter.ago), is_new: true,
          people: letter.who === person.id ? [person] : [person, people.find((one) => one.id === letter.who)], question: null,
        })),
      };
    }
    case "/api/files":
      return {
        files: letters.map((letter) => ({
          id: letter.id, original_filename: `${letter.title}.pdf`, file_size: 184_320, mime_type: "application/pdf",
          created_at: day(letter.ago), processing_status: done, document_title: letter.title, document_type: letter.type, sender: letter.from,
        })),
        pagination: {},
      };
    default:
      return undefined;
  }
}

/** The pictures of the listing in their order: name of the file and the place in the app. */
export const SCENES = [
  ["1-post", "/(tabs)/start"],
  ["2-question", "/(tabs)/ask"],
  ["3-compartment", "/(tabs)/letters?person=anna"],
  ["4-letter", "/(tabs)/file-detail?id=1"],
  ["5-find", "/(tabs)/files"],
  ["6-add", "/(tabs)/"],
];
