// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";

import type { Settings } from "../src/settings/schema.js";
import { AUTOMATIC } from "../src/shared/card-language.js";
import { readStartInputs, settingsReader, type StartReads } from "../src/tooltip/start.js";

const live: Settings = {
  schemaVersion: 1, updatedAt: "2026-12-08T00:00:00Z", namesOnly: true, primary: null, fallbacks: [], update: null, geometric: true,
};

/** Reads that all succeed, with any of them replaced; records what was reported. */
function reads(over: Partial<StartReads> = {}) {
  const reported: string[] = [];
  const r: StartReads = {
    cards: () => Promise.resolve({ "OP01-001": { id: "OP01-001", name: "Roronoa Zoro" } }),
    files: () => Promise.resolve({ maps: {} }),
    settings: () => Promise.resolve({ settings: live }),
    language: () => Promise.resolve("fr"),
    report: (what) => reported.push(what),
    ...over,
  };
  return { r, reported };
}

const fail = () => Promise.reject(new Error("storage is gone"));

describe("readStartInputs", () => {
  it("passes every read through when they all succeed, and reports nothing", async () => {
    const { r, reported } = reads();
    const got = await readStartInputs(r);
    expect(got.settings).toBe(live);
    expect(got.language).toBe("fr");
    expect(got.cards).toEqual({ "OP01-001": { id: "OP01-001", name: "Roronoa Zoro" } });
    expect(got.files).toEqual({ maps: {} });
    expect(reported).toEqual([]);
  });

  it("gives no settings, not the built-in ones, when the settings cannot be read", async () => {
    const { r, reported } = reads({ settings: fail });
    const got = await readStartInputs(r);
    expect(got.settings).toBeNull();
    expect(got.cards).not.toBeNull();
    expect(reported).toEqual(["the settings"]);
  });

  it("gives no card table or map when they cannot be read, and goes on with the rest", async () => {
    const { r, reported } = reads({ cards: fail, files: () => Promise.reject(new SyntaxError("bad JSON")) });
    const got = await readStartInputs(r);
    expect(got.cards).toBeNull();
    expect(got.files).toBeNull();
    expect(got.settings).toBe(live);
    expect(reported.sort()).toEqual(["the card table", "the source-file map"]);
  });

  it("gives Automatic when the card language cannot be read", async () => {
    const { r, reported } = reads({ language: fail });
    expect((await readStartInputs(r)).language).toBe(AUTOMATIC);
    expect(reported).toEqual(["the card language"]);
  });

  it("still starts when every read fails", async () => {
    const { r, reported } = reads({ cards: fail, files: fail, settings: fail, language: fail });
    await expect(readStartInputs(r)).resolves.toEqual({ cards: null, files: null, settings: null, language: AUTOMATIC });
    expect(reported).toHaveLength(4);
  });

  it("treats a read that throws before returning a promise the same way", async () => {
    const { r } = reads({
      settings: () => {
        throw new Error("thrown at once");
      },
    });
    expect((await readStartInputs(r)).settings).toBeNull();
  });
});

describe("settingsReader", () => {
  const other: Settings = { ...live, namesOnly: false };

  /** A reader whose reads wait until the test settles them; records what it applied and reported. */
  function harness() {
    const pending: Array<{ resolve(s: Settings): void; reject(e: Error): void }> = [];
    const applied: Settings[] = [];
    const reported: unknown[] = [];
    const reader = settingsReader({
      read: () => new Promise((resolve, reject) => pending.push({ resolve: (s) => resolve({ settings: s }), reject })),
      apply: (s) => applied.push(s),
      report: (e) => reported.push(e),
    });
    return { reader, pending, applied, reported };
  }
  const settle = () => new Promise((r) => setTimeout(r, 0));

  it("applies a read that succeeds, and is pending only until it settles", async () => {
    const h = harness();
    expect(h.reader.pending).toBe(false);
    h.reader.readAgain();
    expect(h.reader.pending).toBe(true);
    h.pending[0]!.resolve(live);
    await settle();
    expect(h.applied).toEqual([live]);
    expect(h.reader.pending).toBe(false);
  });

  it("keeps an older read's result when a newer read fails", async () => {
    const h = harness();
    h.reader.readAgain();
    h.reader.readAgain();
    h.pending[1]!.reject(new Error("storage is gone"));
    await settle();
    expect(h.reader.pending).toBe(false);
    h.pending[0]!.resolve(live);
    await settle();
    expect(h.applied).toEqual([live]);
    expect(h.reported).toHaveLength(1);
    expect(h.reader.pending).toBe(false);
  });

  it("never lets an older read replace a newer one already applied", async () => {
    const h = harness();
    h.reader.readAgain();
    h.reader.readAgain();
    h.pending[1]!.resolve(other);
    await settle();
    h.pending[0]!.resolve(live);
    await settle();
    expect(h.applied).toEqual([other]);
    expect(h.reader.pending).toBe(false);
  });

  it("reports a read that fails, applies nothing, and is not pending afterwards", async () => {
    const h = harness();
    h.reader.readAgain();
    h.pending[0]!.reject(new Error("storage is gone"));
    await settle();
    expect(h.applied).toEqual([]);
    expect(h.reported).toHaveLength(1);
    expect(h.reader.pending).toBe(false);
  });

  it("treats a read that throws before returning a promise as a failed read", async () => {
    const reported: unknown[] = [];
    const reader = settingsReader({
      read: () => {
        throw new Error("thrown at once");
      },
      apply: () => {
        throw new Error("nothing should be applied");
      },
      report: (e) => reported.push(e),
    });
    reader.readAgain();
    await settle();
    expect(reported).toHaveLength(1);
    expect(reader.pending).toBe(false);
  });
});
