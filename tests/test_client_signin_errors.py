"""Why a sign-in with the organisation did not work, in the sentences of the sign-in page (sign_in.ts SIGNIN_ERRORS)."""
from tests.test_client_rota_visit import cut, node


def test_each_reason_says_what_to_do(client_modules):
    source = (client_modules / 'sign_in.js').read_text(encoding='utf-8')
    said = node(client_modules, cut(source, r'\n(const SIGNIN_ERRORS = \{.*?\n\};)') + '\n'
                + cut(source, r'\n(function takeSigninError\(\) \{.*?\n\})\n') + """
let address='';const writeAddress=a=>{address=a;},say=code=>{globalThis.location={href:'https://rota.example.test/?signin_error='+code+'#schedule'};return [takeSigninError(),address];};
console.log(JSON.stringify(['no_access','unavailable','busy','unknown','constructor'].map(say)));process.exit(0);""")
    assert said == [[words, '/#schedule'] for words in (
        'You don’t have access yet. Ask your admin to add your sign-in and give you a role.',
        'Your organisation’s sign-in isn’t answering. Try again in a few minutes.',
        'Too many attempts. Wait a few minutes, then try again.',
        *['Couldn’t sign you in. Try again.'] * 2)]
