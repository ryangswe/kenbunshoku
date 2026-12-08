// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";

import type { Settings } from "../src/settings/schema.js";
import { AUTOMATIC } from "../src/shared/card-language.js";
import { readStartInputs, type StartReads } from "../src/tooltip/start.js";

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
