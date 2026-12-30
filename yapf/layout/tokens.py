# Copyright 2026 Google Inc. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Standard-library token categories plus layout-only markers (no lexer)."""

import token as _token
from token import *  # noqa: F403

# Not in token.__all__ before Python 3.10. '<>' is only valid with PEP 401's
# __future__ import and missing from every version.
EXACT_TOKEN_TYPES = dict(_token.EXACT_TOKEN_TYPES, **{'<>': _token.NOTEQUAL})
CONTINUATION = _token.N_TOKENS
ASYNC = _token.N_TOKENS + 1
AWAIT = _token.N_TOKENS + 2
tok_name = dict(_token.tok_name)
tok_name.update({CONTINUATION: 'CONTINUATION', ASYNC: 'ASYNC', AWAIT: 'AWAIT'})
