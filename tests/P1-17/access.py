"""X02/X03. Exercise the public API and inspect the committed access revocations."""

import base64
import secrets
import sys

from support import call, client, environment


def check(name):
    with (
        environment(name) as (url, db, key, emit),
        client(url) as owner,
        client(url) as member,
        client(url) as org_admin,
        client(url) as guest,
    ):
        password = "Check2" + secrets.token_hex(8)
        credentials = {"email": "user@example.test", "password": password}
        root = call(owner, "auth/setup", {
            "email": "owner@example.test", "password": password, "setup_key": key,
        }, 201)
        public = root["workspace_id"]
        personal = root["workspaces"][1]["workspace_id"]
        user = call(member, "auth/register", credentials, 201)
        uid = user["principal_id"]
        staff = {"email": "staff@example.test", "role": "admin"}
        invite = call(owner, "auth/invitations", staff, 201)
        staff_user = call(org_admin, "auth/register", {
            "email": staff["email"], "password": password, "invite_token": invite["invite_token"],
        }, 201)
        staff_id = staff_user["principal_id"]
        assert staff_user["role"] == "admin" and not staff_user["workspaces"][0]["is_admin"]
        assert len({u["workspaces"][1]["workspace_id"] for u in [root, user, staff_user]}) == 3
        pub = f"spaces/{public}"
        call(guest, pub + "/members", status=401)
        call(member, f"spaces/{personal}/members", status=403)
        call(owner, f"spaces/{personal}/candidates", status=403)
        call(owner, f"spaces/{personal}/archive", {}, 403)
        call(member, "spaces", {"name": "工作组"}, 403)
        call(member, pub + "/invitations", {"principal_id": uid}, 403)
        call(org_admin, pub + "/candidates", status=403)
        for actor, context in [(member, user), (org_admin, staff_user)]:
            response = call(actor, pub + "/members")
            rows = response["members"]
            assert len(rows) == 3
            assert [row["email"] for row in rows if "email" in row] == [context["email"]]
            assert root["email"] not in str(response)
        assert len([r for r in call(owner, pub + "/members")["members"] if "email" in r]) == 3
        emit("public_directory", accounts=3, other_email={"member": 0, "org_admin": 0, "owner": 2})

        rgba = base64.b64encode(bytes([20, 100, 220, 255]) * 96 * 96).decode()
        call(member, "auth/avatar", {"rgba": rgba, "principal_id": root["principal_id"]}, 422)
        call(member, "auth/avatar", {"rgba": "<svg/>"}, 422, code="invalid_avatar")
        call(member, "auth/avatar", {"rgba": rgba}, 204)
        portraits = [r for r in call(owner, pub + "/members")["members"] if "avatar" in r]
        assert [r["principal_id"] for r in portraits] == [uid]
        assert portraits[0]["avatar"].startswith("data:image/png;base64,iVBOR")
        emit("avatar", target=uid, others_changed=0, rejects=["other_target", "invalid_image"])

        shared = call(owner, "spaces", {"name": "工作组"}, 201)["workspace_id"]
        path = f"spaces/{shared}"
        call(member, path + "/members", status=403)
        call(org_admin, path + "/candidates", status=403)
        directory = call(owner, path + "/candidates")["candidates"]
        assert {r["email"] for r in directory} == {credentials["email"], staff["email"]}
        call(owner, path + "/invitations", {"principal_id": uid}, 201)
        call(owner, path + "/invitations", {"principal_id": uid}, 409)
        call(owner, path + "/invitations/" + uid, status=204, method="DELETE")
        assert call(member, "auth/login", credentials)["workspace_id"] == public
        call(owner, path + "/invitations", {"principal_id": uid}, 201)
        assert call(member, "auth/login", credentials | {"workspace_id": public})["workspace_id"] == shared
        call(member, path + "/candidates", status=403)
        target = path + "/members/" + uid
        call(owner, target, {"role": "admin"}, 204, method="PATCH")
        limited = call(member, path + "/candidates")
        assert limited == {"candidates": [{"principal_id": staff_id, "invited": False}]}
        assert staff["email"] not in str(limited)
        call(member, target, {"role": "member"}, 403, method="PATCH")
        call(member, path + "/invitations", {"principal_id": staff_id}, 201)
        call(owner, target, {"role": "member"}, 204, method="PATCH")
        call(member, path + "/candidates", status=403)
        assert not call(owner, path + "/candidates")["candidates"][0]["invited"]
        emit("candidate_mail", neither=403, org_only=403, space_only_email=0,
             both_email=2, after_demotion=403, stale_invites=0)
        call(owner, target, status=204, method="DELETE")
        stale = {"X-Workspace-Id": shared, "X-Expected-Principal-Id": uid}
        call(member, "conversations", status=403, code="forbidden", headers=stale)
        call(member, "auth/avatar", {"rgba": rgba}, 403, code="forbidden", headers=stale)
        call(member, "conversations", status=403, headers={"X-Expected-Principal-Id": staff_id})
        call(member, "conversations", headers={"X-Principal-Id": staff_id})
        assert call(member, "auth/me")["workspace_id"] == public
        call(member, "auth/workspace", {"workspace_id": shared}, 403)
        call(member, path + "/members", status=403)
        assert call(member, "auth/login", credentials | {"workspace_id": shared})["workspace_id"] == public
        call(owner, path + "/invitations", {"principal_id": uid}, 201)
        assert call(member, "auth/login", credentials)["workspace_id"] == shared
        call(member, path + "/candidates", status=403)
        emit("revoke", stale_headers=403, stale_link_landed=public, invited_again=shared, retained_admin=False)

        call(owner, pub + "/archive", {}, 409, code="replacement_required")
        call(owner, pub, status=409, method="DELETE", code="replacement_required")
        call(owner, pub + "/archive", {"replacement_id": personal}, 403)
        call(owner, pub + "/archive", {"replacement_id": public}, 409)
        call(owner, path + "/archive", {}, 204)
        assert call(member, "auth/me")["workspace_id"] == public
        assert call(member, "auth/login", credentials | {"workspace_id": shared})["workspace_id"] == public
        call(owner, pub + "/archive", {"replacement_id": shared}, 403)
        assert db.execute("SELECT count(*) FROM membership WHERE workspace_id=%s AND enabled",
                          (shared,)).fetchone() == (0,)
        replacement = call(owner, "spaces", {"name": "下一公共空间"}, 201)["workspace_id"]
        call(owner, pub + "/archive", {"replacement_id": replacement}, 204)
        for actor in [owner, member, org_admin]:
            context = call(actor, "auth/me")
            assert context["workspace_id"] == replacement
            assert context["workspaces"][0]["kind"] == "public"
            assert public not in [s["workspace_id"] for s in context["workspaces"]]
            call(actor, "auth/workspace", {"workspace_id": public}, 403)
        fresh = call(guest, "auth/register", credentials | {"email": "new@example.test"}, 201)
        assert fresh["workspace_id"] == replacement
        assert call(member, "auth/login", credentials | {"workspace_id": public})["workspace_id"] == replacement
        assert db.execute("SELECT count(*) FROM workspace WHERE kind='public'").fetchone() == (1,)
        emit("archive", old_public=public, old_shared=shared, no_replacement=[409, 409],
             replacement=replacement, transferred_members=3, new_member_landed=fresh["workspace_id"],
             external_calls=0)


if __name__ == "__main__":
    check(sys.argv[1])
