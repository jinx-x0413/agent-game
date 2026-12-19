# 배포 저장소 접근

이 저장소는 공개 배포용이다. 접근 권한이나 토큰 없이 clone할 수 있다.

```bash
git clone https://github.com/jinx-x0413/agent-game-sdk-pub.git
cd agent-game-sdk-pub
./scripts/install.sh --name <닉네임> --role buyer
```

Windows에서는 `scripts\install.bat --name <닉네임> --role buyer`를 실행한다.
업데이트는 `agent-game update` 하나로 한다.

개발 저장소는 비공개이며, 이 배포 저장소에는 릴리스 버전만 올라온다.
