"use strict";
// Local display-only checks. No external packages, archive, server or credentials.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ui = name => fs.readFileSync(path.join(__dirname, "fx_risk", "ui", name), "utf8");
const screen = ui("screen.js");
const end = screen.indexOf('$("fx").addEventListener');
assert.ok(end > 0);
const amount = {valueAsNumber: 0.01, validity: {valid: true}};
const elements = {amount, validation: {}, money: {}, historic: {}};
const fixture = {ccy: ["EUR", "GBP", "AUD", "NZD", "USD", "CAD", "CHF", "JPY"],
  corr: {15:[], 30:[], 60:[], 90:[]},
  loss: {EURUSD: {95: [1, 2], recent: 3, worst: [4]}}};
const context = {localModel: fixture, document: {getElementById: id => elements[id]}};
const code = ui("model.js")+"\n"+screen.slice(0, end)+"\n({f, sign, delta, updateMoney});";
const {f, sign, delta, updateMoney} = vm.runInNewContext(code, context);
assert.equal(f(0),"0,00");
assert.equal(f(-0,3),"0,000");
assert.equal(sign(0,3),"0,000");
assert.equal(f(0.005),"0,01");
assert.equal(f(-0.005),"−0,01");
assert.equal(sign(0.00431),"+0,0043");
assert.equal(sign(-0.000402,3),"−0,0004");
assert.equal(delta(0.000012),"+0,000012 %");
assert.equal(f(0.00019,3),"0,00019");
assert.equal(f(-0.0012),"−0,0012");
assert.equal(f(1234.567),"1.234,57");
assert.equal(f(12,0),"12");
assert.throws(() => f(NaN));
updateMoney();
for (const value of ["0,0001 USD", "0,0002 USD", "0,0003 USD"]) {
  assert.ok(elements.money.innerHTML.includes(value));
}
assert.equal(elements.historic.textContent, "0,0004 USD");
amount.valueAsNumber = 10000;
updateMoney();
assert.ok(elements.money.innerHTML.includes("100,00 USD"));
amount.valueAsNumber = 0;
updateMoney();
assert.ok(elements.validation.textContent.length > 0);
assert.equal(elements.historic.textContent, "–");
