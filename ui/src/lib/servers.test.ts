import { expect, test } from "vitest";
import type { ServerRead } from "$lib/api/client";
import { forgottenNote, instanceOrigin, passwordsStay, serverAddress, sudoPasswordStays } from "$lib/servers";

test("serverAddress", () => {
  expect(serverAddress({ kind: "this_machine", username: null, host: null, port: 22 })).toBe("This machine");
  expect(serverAddress({ kind: "ssh", username: "u", host: "h", port: 22 })).toBe("u@h:22");
});

test("instanceOrigin", () => {
  expect(instanceOrigin({ source: "systemd", name: "v.service", image: "" })).toBe("systemd · v.service");
  expect(instanceOrigin({ source: "systemd-user", name: "v.service", image: "" })).toBe("systemd --user · v.service");
  expect(instanceOrigin({ source: "docker", name: "v", image: "vllm/vllm-openai" })).toBe("vllm/vllm-openai");
});

test("passwordsStay follows the machine, not the name", () => {
  const server = { kind: "ssh", host: "h", port: 22, jump_server_id: null, host_key_fingerprint: "SHA256:x" } as ServerRead;
  const same = { kind: "ssh", host: "h", port: 22, jump: null } as const;
  expect(passwordsStay(server, same)).toBe(true);
  expect(passwordsStay(server, { ...same, host: "other" })).toBe(false);
  expect(passwordsStay(server, { ...same, port: 2222 })).toBe(false);
  expect(passwordsStay(server, { ...same, kind: "this_machine" })).toBe(false);
  // A recorded host key proves the machine, whatever the route to it.
  expect(passwordsStay(server, { ...same, jump: 3 })).toBe(true);
  expect(passwordsStay({ ...server, host_key_fingerprint: null }, { ...same, jump: 3 })).toBe(false);
  // This machine has no address to change.
  const local = { ...server, kind: "this_machine", host: null } as ServerRead;
  expect(passwordsStay(local, { ...same, kind: "this_machine", host: "" })).toBe(true);
});

test("sudoPasswordStays follows the user too", () => {
  const server = { kind: "ssh", host: "h", port: 22, username: "ubuntu", jump_server_id: null, host_key_fingerprint: "SHA256:x" } as ServerRead;
  const same = { kind: "ssh", host: "h", port: 22, username: "ubuntu", jump: null } as const;
  expect(sudoPasswordStays(server, same)).toBe(true);
  expect(sudoPasswordStays(server, { ...same, username: "mallory" })).toBe(false);
  expect(sudoPasswordStays(server, { ...same, host: "other" })).toBe(false);
});

test("forgottenNote names the untested servers behind a jump host", () => {
  const behind = (id: number, jump: number | null, tested: boolean, has_password = true) =>
    ({ id, name: `s${id}`, jump_server_id: jump, host_key_fingerprint: tested ? "SHA256:x" : null, has_password }) as ServerRead;
  const jump = behind(1, null, true);
  // s3 sits behind s2, which is proven by its own host key.
  expect(forgottenNote(jump, [jump, behind(2, 1, true), behind(3, 2, false)])).toBeNull();
  expect(forgottenNote(jump, [jump, behind(4, 1, false)])).toBe(
    "s4 never passed a connection test, so its saved password is deleted too. Enter it again there.",
  );
  // s4 has nothing stored, but the way on to s5 still goes through it.
  expect(forgottenNote(jump, [jump, behind(4, 1, false, false), behind(5, 4, false), behind(6, 1, false)])).toBe(
    "s5 and s6 never passed a connection test, so their saved passwords are deleted too. Enter them again there.",
  );
});
