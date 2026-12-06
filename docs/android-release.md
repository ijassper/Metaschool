# Ingrid 학생 앱 release APK 배포

## 최초 한 번: 서명키 생성

PowerShell에서 다음 명령을 실행합니다.

```powershell
cd C:\GitHub\Metaschool\android-student
.\scripts\create-release-keystore.ps1
```

다음 두 파일을 암호화된 외장 저장소 등에 함께 백업해야 합니다.

- `android-student/signing/ingrid-student-release.jks`
- `android-student/keystore.properties`

두 파일은 Git에 포함되지 않습니다. 하나라도 잃으면 이미 설치된 앱을 같은 앱으로 업데이트할 수 없습니다.

## APK 생성

```powershell
cd C:\GitHub\Metaschool\android-student
.\scripts\build-release.ps1
```

성공하면 다음 파일이 생성됩니다.

```text
C:\GitHub\Metaschool\releases\ingrid-student.apk
```

## 운영 서버에 업로드

생성된 APK를 서버의 아래 경로에 업로드합니다.

```text
/web/metaschool/releases/ingrid-student.apk
```

로컬 프로젝트 루트에서 업로드 스크립트를 실행하면 파일 크기와 SHA-256을 확인한 뒤 정해진 서버 경로로 전송합니다.

```powershell
cd C:\GitHub\Metaschool
.\upload-android.ps1
```

서버 주소나 계정이 바뀐 경우에만 매개변수로 지정합니다.

```powershell
.\upload-android.ps1 -ServerHost "서버주소" -ServerUser "계정명"
```

파일이 존재하면 `/accounts/student-app/` 페이지의 QR 코드와 다운로드 버튼이 자동 활성화됩니다.

## 앱 업데이트

업데이트를 배포할 때는 `android-student/version.properties`의 `versionCode`를 올리고 `versionName`을 변경합니다. 앱 빌드와 서버 기본값이 이 파일을 함께 읽습니다. 운영 환경에 `ANDROID_STUDENT_APP_VERSION`과 `ANDROID_STUDENT_APP_VERSION_CODE`가 설정되어 있다면 새 버전과 맞춥니다. 기존 서명키로 만든 새 APK를 서버에 업로드한 뒤 웹 코드를 배포하고, `/accounts/student-app/version/` 응답에서 버전과 `apk_available`을 확인합니다.
