
#pragma once

#include "CoreMinimal.h"
#include "UPyCodeGenerator.generated.h"

USTRUCT(BlueprintType)
struct FNativeModuleMethodJsonInfo
{
	GENERATED_BODY()

	UPROPERTY()
	FString MethodName;

	UPROPERTY()
	FString MethodDoc;

	UPROPERTY()
	int64 PyMethodFlags = 0;	
};

USTRUCT(BlueprintType)
struct FNativeModuleJsonInfo
{
	GENERATED_BODY()

	UPROPERTY()
	FString ModuleName;
	
	UPROPERTY()
	TArray<FNativeModuleMethodJsonInfo> NativeMethods;
};

class FUPyCodeGenerator
{
public:
	static FUPyCodeGenerator& Get();
	
	void GenerateAllCode();

private:
	FUPyCodeGenerator();

	void SaveJsonToFile() const;
};
