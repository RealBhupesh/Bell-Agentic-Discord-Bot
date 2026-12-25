// Copyright (c) OpenAI. All rights reserved.
"use strict";

const VERSION = "1.2.0";

module.exports = {
  VERSION,
  ...require("./text"),
  ...require("./layout"),
  ...require("./util"),
};
